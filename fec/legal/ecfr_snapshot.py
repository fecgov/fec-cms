"""Read raw Title 11 API XML from the published CMS snapshot."""

import datetime
import logging
import re
import threading
import time
from functools import lru_cache
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree

import requests
from django.conf import settings

from legal.regulation_text import format_ecfr_xml_section

logger = logging.getLogger(__name__)
MAX_SNAPSHOT_BYTES = 20 * 1024 * 1024
snapshot_session = requests.Session()


def snapshot_only():
    return bool(getattr(settings, 'ECFR_SNAPSHOT_ONLY', False))


class _SnapshotState:
    def __init__(self):
        self.lock = threading.Lock()
        self.snapshot = None
        self.validator = {}
        self.next_check = 0


@lru_cache(maxsize=4)
def _source_state(url):
    return _SnapshotState()


def _read_source(source, state):
    """Return validated XML data and conditional HTTP headers."""
    headers = state.validator
    with snapshot_session.get(source, headers=headers, timeout=(3, 5), stream=True) as response:
        if response.status_code == 304:
            if state.snapshot is None:
                raise ValueError('Received 304 without a saved snapshot')
            return state.snapshot, headers
        response.raise_for_status()
        body = bytearray()
        for chunk in response.iter_content(chunk_size=65536):
            body.extend(chunk)
            if len(body) > MAX_SNAPSHOT_BYTES:
                raise ValueError('Snapshot exceeds the size limit')
        validators = {}
        if response.headers.get('ETag'):
            validators['If-None-Match'] = response.headers['ETag']
        elif response.headers.get('Last-Modified'):
            validators['If-Modified-Since'] = response.headers['Last-Modified']
        return build_snapshot(bytes(body), source), validators


def load_snapshot(date='current'):
    source = settings.ECFR_SNAPSHOT_URL
    if not source:
        return None
    state = _source_state(source)
    with state.lock:
        if time.monotonic() >= state.next_check:
            state.next_check = time.monotonic() + max(1, settings.ECFR_SNAPSHOT_REFRESH_SECONDS)
            try:
                state.snapshot, state.validator = _read_source(source, state)
            except (requests.RequestException, ValueError):
                logger.warning('Unable to refresh eCFR XML snapshot: %s', source, exc_info=True)
        snapshot = state.snapshot
    if snapshot is None or (date != 'current' and (not snapshot['as_of'] or date != snapshot['as_of'])):
        return None
    return snapshot


def snapshot_metadata(snapshot):
    return {key: snapshot[key] for key in ('as_of', 'last_amended_on', 'retrieved_at')}


def snapshot_structure(date='current'):
    snapshot = load_snapshot(date)
    if snapshot is not None:
        return {**snapshot['structure'], 'snapshot': snapshot_metadata(snapshot)}
    return None


def snapshot_section(section):
    snapshot = load_snapshot()
    if snapshot is None:
        return None
    # A readable full-title snapshot can also answer "section not found."
    record = snapshot['sections'].get(section)
    return {
        'text': '',
        'regulation': record['regulation'] if record else None,
        'error': False,
        'error_message': None,
        'status_code': 404 if not record or record['reserved'] else 200,
        'snapshot': snapshot_metadata(snapshot),
    }


def _parse_title_xml(xml):
    if isinstance(xml, bytes):
        xml = xml.decode('utf-8-sig')
    if '<!DOCTYPE' in xml.upper() or '<!ENTITY' in xml.upper():
        raise ValueError('XML document declarations are not supported')
    try:
        root = ElementTree.fromstring(xml)
    except ElementTree.ParseError as error:
        raise ValueError('Malformed eCFR XML') from error
    title = root.find('DIV1[@N="11"]')
    if root.tag != 'ECFR' or title is None:
        raise ValueError('Expected the complete Title 11 XML document')
    return root, title


def structure_from_xml(title):
    """Use the XML's own chapter/part/subpart/section hierarchy for navigation."""
    types = {
        'TITLE': 'title', 'CHAPTER': 'chapter', 'SUBCHAP': 'subchapter',
        'PART': 'part', 'SUBPART': 'subpart', 'SUBJGRP': 'subject_group', 'SECTION': 'section',
    }

    def convert(element):
        identifier = element.get('N', '')
        node_type = types.get(element.get('TYPE'))
        heading = element.find('HEAD')
        if not identifier or not node_type or heading is None:
            raise ValueError('Incomplete or unsupported XML hierarchy')
        label = ' '.join(''.join(heading.itertext()).split())
        prefix = (
            r'^(?:§{1,2}|titles?|chapters?|subchapters?|parts?|subparts?)\s*'
            + re.escape(identifier) + r'(?:\s*[—–-]\s*|\s+|$)'
        )
        description = re.sub(prefix, '', label, count=1, flags=re.IGNORECASE)
        children = []
        if node_type != 'section':
            for child in element:
                if child.tag.startswith('DIV') and child.get('TYPE'):
                    children.append(convert(child))
        node = {
            'identifier': identifier,
            'type': node_type,
            'label': label,
            'label_description': description,
            'reserved': bool(re.search(r'\[Reserved\]', label, re.IGNORECASE)),
            'children': children,
        }

        descendants = [child.get('N') for child in element.iter('DIV8')] if node_type != 'section' else []
        if descendants:
            node['descendant_range'] = (
                descendants[0].split('-')[0] + ' - ' + descendants[-1].split('-')[-1]
            )
        return node

    structure = convert(title)
    if not any(node['identifier'] == 'I' and node['type'] == 'chapter' for node in structure['children']):
        raise ValueError('Title 11 has no FEC chapter')
    return structure


def build_snapshot(xml, source=''):
    from legal.regulations import ecfr_section_identifiers

    root, title = _parse_title_xml(xml)
    structure = structure_from_xml(title)
    filename = unquote(urlsplit(source).path).rsplit('/', 1)[-1]
    dates = set(re.findall(r'(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)', filename))
    if len(dates) > 1:
        raise ValueError('Snapshot filename has ambiguous dates')
    as_of = next(iter(dates), None)
    if as_of:
        if datetime.date.fromisoformat(as_of) > datetime.datetime.now(datetime.timezone.utc).date():
            raise ValueError('Snapshot date is in the future')
    amendment_dates = [volume.get('AMDDATE') for volume in root.findall('VOLUME') if volume.get('AMDDATE')]
    for value in amendment_dates:
        datetime.date.fromisoformat(value)
    last_amended_on = max(amendment_dates, default=None)
    if not as_of and not last_amended_on:
        raise ValueError('Snapshot has neither a dated filename nor XML amendment metadata')
    if as_of and last_amended_on and as_of < last_amended_on:
        raise ValueError('Snapshot date precedes the XML amendment date')
    section_elements = list(title.iter('DIV8'))
    sections = dict(format_ecfr_xml_section(element, as_of) for element in section_elements)
    if len(sections) != len(section_elements):
        raise ValueError('Snapshot contains duplicate section citations')

    for citation, record in list(sections.items()):
        if record['reserved']:
            for target in ecfr_section_identifiers(citation):
                sections.setdefault(target, record)
    if not sections:
        raise ValueError('Snapshot has no sections')
    return {
        'as_of': as_of,
        'last_amended_on': last_amended_on,
        'retrieved_at': datetime.datetime.now(datetime.timezone.utc).isoformat(),
        'structure': structure,
        'sections': sections,
    }

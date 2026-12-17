from django.shortcuts import render, redirect
from django.http import Http404, HttpResponseGone, HttpResponseRedirect
from django.urls import reverse

import datetime
import re
import boto3  # rulemaking comments
import json  # rulemaking comments
import os  # rulemaking comments
import uuid  # rulemaking comments
import requests  # reCAPTCHA for rulemaking comments
from botocore.client import Config  # rulemaking comments
from datetime import timezone  # rulemaking comments
import logging

from data import api_caller
from data import ecfr_caller
from data import constants
from legal import regulations
from django.http import JsonResponse  # rulemaking comments
from fec import settings  # rulemaking comments


logger = logging.getLogger(__name__)


def get_legal_search_query_length_error():
    max_length = settings.LEGAL_SEARCH_MAX_QUERY_LENGTH
    return (
        f"Search terms must be {max_length} characters or fewer. "
        "Please shorten your search and try again."
    )


def validate_legal_search_query(query, q_proximities=None, query_exclude=''):
    max_length = settings.LEGAL_SEARCH_MAX_QUERY_LENGTH
    error_fields = []
    # Count include and exclude terms together when they arrive separately.
    combined_query = f"{query} {query_exclude}".strip()

    if len(combined_query) > max_length:
        error_fields.append('search')

    if any(len(q_proximity) > max_length for q_proximity in (q_proximities or [])):
        error_fields.append('q_proximity')

    if not error_fields:
        return None, []

    return get_legal_search_query_length_error(), error_fields


def get_s3_client():
    return boto3.client(
        's3',
        config=Config(signature_version='s3v4'),
        aws_access_key_id=settings.FEC_RULEMAKING_S3_ACCESS_KEY_ID,
        aws_secret_access_key=settings.FEC_RULEMAKING_S3_SECRET_ACCESS_KEY,
        region_name=settings.FEC_RULEMAKING_S3_REGION_NAME,
    )


def save_rulemaking_comments(request):
    MAX_FILE_SIZE = 5000000

    # If not 'post', reject
    if request.method != 'POST':
        return JsonResponse({'status': 405, 'ok': False, 'message': 'POST required', }, status=405)

    # Test for valid data format, return if invalid json
    try:
        data = json.loads(request.body)
    except Exception:
        return JsonResponse({'status': 400, 'ok': False, 'message': 'Invalid JSON'}, status=400)

    # Is the rulemaking still open for comment?
    rulemaking = api_caller.load_legal_rulemaking(data.get('rm_no', '').strip())
    if rulemaking == []:
        return JsonResponse({'status': 404, 'ok': False, 'message': 'Rulemaking not found'}, status=404)
    if rulemaking['is_open_for_comment'] is False:
        return JsonResponse({'status': 410, 'ok': False, 'message': 'Commenting has closed'}, status=410)

    # Are specific document(s) still eligible for comment?
    doc_id = data.get('doc_id')
    if doc_id:
        docs_that_can_receive_comments = rulemaking_docs_that_can_receive_comments(rulemaking)
        doc_can_receive_comments = any(
            int(doc['doc_id']) == int(doc_id) for doc in docs_that_can_receive_comments
        )

        if not doc_can_receive_comments:
            return JsonResponse({'status': 410, 'ok': False, 'message': 'This document is not accepting comments'},
                                status=410)
    else:
        return JsonResponse({'status': 400, 'ok': False, 'message': 'Document ID is required'}, status=400)

    # Checking reCAPTCHA
    if not data.get('g-recaptcha-response'):
        return JsonResponse({'status': 400, 'ok': False, 'message': 'Invalid reCAPTCHA'}, status=400)
    else:
        verifyRecaptcha = requests.post(
            'https://www.google.com/recaptcha/api/siteverify',
            data={
                'secret': settings.FEC_RECAPTCHA_SECRET_KEY,
                'response': data['g-recaptcha-response'],
            },
        )
        recaptchaResponse = verifyRecaptcha.json()

        if not recaptchaResponse['success']:
            # if recaptcha failed, return failure
            return JsonResponse(
                {'status': 500, 'ok': False, 'message': 'reCAPTCHA failed', 'recaptcha_error': True},
                status=500
            )

        # Start with the common, shared, required values
        to_submit = {
            'doc_id': data.get('doc_id', '').strip(),
            'doc_type_label': data.get('doc_type_label', '').strip(),
            'doc_url': data.get('doc_url', '').strip(),

            'rm_id': data.get('rm_id', '').strip(),
            'rm_name': data.get('rm_name', '').strip(),
            'rm_no': data.get('rm_no', '').strip(),

            'representedEntityConnection': (data.get('representedEntityConnection') or '').strip(),
            'representedEntityType': (data.get('representedEntityType') or '').strip(),
            'representedEntityTypeID': None,  # calculated below, after all commenters are processed

            'commenters[0].firstName': (data.get('commenters[0].firstName') or '').strip(),
            'commenters[0].lastName': (data.get('commenters[0].lastName') or '').strip(),
            'commenters[0].addressType': (data.get('commenters[0].addressType') or '').strip(),
            'commenters[0].mailingCity': (data.get('commenters[0].mailingCity') or '').strip(),
            'commenters[0].mailingState': (data.get('commenters[0].mailingState') or '').strip(),
            'commenters[0].mailingCountry': (data.get('commenters[0].mailingCountry') or '').strip(),
            'commenters[0].emailAddress': (data.get('commenters[0].emailAddress') or '').strip(),
        }

        # If they'd like to testify, save that and their phone number
        if data.get('commenters[0].testify'):
            to_submit['commenters[0].testify'] = data.get('commenters[0].testify')
            to_submit['commenters[0].phone'] = data.get('commenters[0].phone')

        # If we're including law firm information, add those
        if data.get('lawfirm'):
            to_submit['commenters[0].representedEntity.orgName'] = \
                (data.get('commenters[0].representedEntity.orgName') or '').strip()
            to_submit['commenters[0].representedEntity.addressType'] = \
                (data.get('commenters[0].representedEntity.addressType') or '').strip()
            to_submit['commenters[0].representedEntity.mailingAddressStreet'] = \
                (data.get('commenters[0].representedEntity.mailingAddressStreet') or '').strip()
            to_submit['commenters[0].representedEntity.mailingCity'] = \
                (data.get('commenters[0].representedEntity.mailingCity') or '').strip()
            to_submit['commenters[0].representedEntity.mailingState'] = \
                (data.get('commenters[0].representedEntity.mailingState') or '').strip()
            to_submit['commenters[0].representedEntity.mailingZip'] = \
                (data.get('commenters[0].representedEntity.mailingZip') or '').strip()
            to_submit['commenters[0].representedEntity.mailingCountry'] = \
                (data.get('commenters[0].representedEntity.mailingCountry') or '').strip()
            to_submit['commenters[0].representedEntity.emailAddress'] = \
                (data.get('commenters[0].representedEntity.emailAddress') or '').strip()

        # For an unlimited number of commenters,
        commenter_num = 1
        while data.get('commenters[' + str(commenter_num) + '].commenterType'):
            prefix = 'commenters[' + str(commenter_num) + ']'
            # Is the commenter an individual or organization?
            commenterType = (data.get(prefix + '.commenterType') or '').strip()
            to_submit[prefix + '.commenterType'] = commenterType

            # For organizations, set firstName and lastName to '' (else save whatever comes in)
            to_submit[prefix + '.firstName'] = \
                '' if commenterType == 'organization' else (data.get(prefix + '.firstName') or '').strip()
            to_submit[prefix + '.lastName'] = \
                '' if commenterType == 'organization' else (data.get(prefix + '.lastName') or '').strip()

            # For individuals, set orgName to '' (else save whatever comes in)
            to_submit[prefix + '.orgName'] = \
                '' if commenterType == 'individual' else (data.get(prefix + '.orgName') or '').strip()

            to_submit[prefix + '.addressType'] = (data.get(prefix + '.addressType') or '').strip()
            to_submit[prefix + '.mailingCity'] = (data.get(prefix + '.mailingCity') or '').strip()
            to_submit[prefix + '.mailingState'] = (data.get(prefix + '.mailingState') or '').strip()
            to_submit[prefix + '.mailingCountry'] = (data.get(prefix + '.mailingCountry') or '').strip()
            to_submit[prefix + '.emailAddress'] = (data.get(prefix + '.emailAddress') or '').strip()
            commenter_num += 1

        # Derive representedEntityTypeID from the combination of:
        # * representedEntityType (self, counsel, representative, or other)
        # * the type of the additional commenters (individual or organization),
        # * how many additional commenters there are
        #
        # commenter[0] is always the submitter (the attorney, officer, etc.).
        # commenter[1], commenter[2], etc. are the people/orgs being represented.
        # The frontend enforces that all additional commenters share the same type,
        # so commenter[1].commenterType is used as the representative type for the whole group.
        #
        # Mapping:
        #   0  REP_SELF                       representedEntityType = 'self'
        #   1  REP_ANOTHER_PERSON_AS_COUNSEL  representedEntityType = 'counsel' + exactly 1 individual commenter
        #   2  REP_GROUP_OF_IND_AS_MEMBER     representedEntityType = 'rep' + individual(s) (any count)
        #   3  REP_GROUP_OF_IND_AS_COUNSEL    representedEntityType = 'counsel' + 2 or more individual commenters
        #   4  REP_ORG_AS_OFFICER             representedEntityType = 'rep' + organization(s) (any count)
        #   5  REP_ORG_OR_GROUP_AS_COUNSEL    representedEntityType = 'counsel' + organization(s) (any count)
        #   6  REP_OTHER                      representedEntityType = 'other'
        rep_type = to_submit.get('representedEntityType', '')
        # commenter_num started at 1 and incremented per commenter, remove the submitter
        commenter_count = commenter_num - 1
        first_commenter_type = to_submit.get('commenters[1].commenterType', '')

        if rep_type == 'self':
            represented_entity_type_id = 0
        elif rep_type == 'counsel' and first_commenter_type == 'individual' and commenter_count == 1:
            # Counsel to a single individual (only commenter[1] present)
            represented_entity_type_id = 1
        elif rep_type == 'rep' and first_commenter_type == 'individual':
            # Representative/member of a group of individuals (any count)
            # There is no "rep of one individual" category, so this maps to the group ID 2 regardless
            represented_entity_type_id = 2
        elif rep_type == 'counsel' and first_commenter_type == 'individual' and commenter_count >= 2:
            # Counsel to a group of individuals (commenter[2]+ present)
            represented_entity_type_id = 3
        elif rep_type == 'rep' and first_commenter_type == 'organization':
            # Officer/representative, or member of an organization or group of organizations
            represented_entity_type_id = 4
        elif rep_type == 'counsel' and first_commenter_type == 'organization':
            # Counsel to an organization or a group of organizations
            represented_entity_type_id = 5
        elif rep_type == 'other':
            # Other, submitting on behalf of another
            represented_entity_type_id = 6
        else:
            represented_entity_type_id = None

        to_submit['representedEntityTypeID'] = represented_entity_type_id

        # Add the comments
        to_submit['comments'] = data.get('comments', '').strip()
        to_submit['filenames'] = []

        allowed_file_types = ['.doc', '.docx', '.pdf', '.rtf', '.txt', '.xls', '.xlsx']

        # Because we can have 0-3 files and they could be in any of the fields,
        # reject the submission if any are too large
        for field_name in ['files[0].size', 'files[1].size', 'files[2].size']:
            if data.get(field_name) > MAX_FILE_SIZE:  # 5 MB
                return JsonResponse({'status': 413, 'ok': False, 'message': 'File size too large'}, status=413)
            # Yes, we aren't adding the .size values to to_submit[]

        # otherwise, add the ones with values.
        i = 0
        for field_name in ['files[0].name', 'files[1].name', 'files[2].name']:
            if data.get(field_name):
                filename = data.get(field_name)
                ext = os.path.splitext(filename)[1]  # [0] is the root, [1] is the ext
                if ext and ext in allowed_file_types:
                    to_submit['filenames'].append(str(i) + '-' + filename)
                    i += 1
                else:
                    # If we know one is the wrong extension, reject it before saving the data
                    return JsonResponse({'status': 400, 'ok': False, 'message': 'Invalid file type'}, status=400)

        # TODO: report missing fields?

        if to_submit['comments'] and len(to_submit['comments']) > 4000:
            return JsonResponse({'error': 'Comment is too long.'}, status=400)

        if not to_submit['filenames'] and len(to_submit['comments']) < 2:
            return JsonResponse({'error': 'Missing comments and files.'}, status=400)

        # Submission ID is used later to keep folders and files together
        # Uses submission time prefixes in YYYYMMDDHHMMSS format for easier sorting
        submission_id = str(uuid.uuid4())
        submit_time = datetime.datetime.now(timezone.utc)
        formatted_submission_time = submit_time.strftime('%Y%m%d%H%M%S')
        submitted_at = submit_time.isoformat()
        bucket = settings.FEC_RULEMAKING_BUCKET_NAME

        # Generate JSON content for submission file
        # submission_record = {
        to_submit['submission_id'] = submission_id
        to_submit['submitted_at'] = submitted_at

        s3_client = get_s3_client()
        prefix = f'rulemaking-submissions/{formatted_submission_time}-{submission_id}'
        key = f'{prefix}/{submission_id}-comment_submission_data.json'

        s3_client.put_object(
            Bucket=bucket,
            Key=key,
            Body=json.dumps(to_submit, indent=2).encode('utf-8'),
            ContentType='application/json'
        )

        # Generate presigned URLs for files
        presigned_urls = {}
        for filename in to_submit['filenames']:
            presigned_url = s3_client.generate_presigned_post(
                Bucket=bucket,
                Key=f'{prefix}/{submission_id}-{filename}',
                Fields={'acl': 'private'},
                Conditions=[
                    {'acl': 'private'},
                    ['starts-with', '$key', f'{prefix}/'],
                    ['content-length-range', 0, MAX_FILE_SIZE],
                ],
                ExpiresIn=60,  # 1 minute
            )
            presigned_urls[filename] = presigned_url

        return JsonResponse({
            'presigned_urls': presigned_urls,
            'ok': True,
            'status': 200,
            'submission_id': submission_id,
            'submitted_at': submitted_at,
        })


def parse_query(q):
    # Split the string by space and then find strings that start with - and collect them
    query_split = q.split(' ')
    exclude_words = [x for x in query_split if x.startswith('-')]
    # Remove the first character of each word in the list
    filtered_words = [word[1:] for word in exclude_words]
    query_exclude = ' '.join(filtered_words)
    # Filter the original_list to remove words that are in prefix_set
    query = ' '.join([word for word in query_split if word not in exclude_words])
    return query, query_exclude


def advisory_opinions_landing(request):
    today = datetime.date.today()
    ao_min_date = today - datetime.timedelta(weeks=26)
    recent_aos = api_caller.load_legal_search_results(
        query='',
        query_exclude='',
        query_type='advisory_opinions',
        ao_doc_category_id=['F', 'W'],  # TODO: this is erring, expecting a string
        ao_min_issue_date=ao_min_date
    )

    pending_aos = api_caller.load_legal_search_results(
        query='',
        query_exclude='',
        query_type='advisory_opinions',
        ao_doc_category_id='R',
        ao_status='Pending'
    )

    """ The following loop checks the currently iterated AO's doc dict for a document
    of category: "AO Request, Supplemental Material, and Extensions of Time",
    and if it matches the pattern in the regex, it parses the date.
    If the date is not expired, then it adds an item to the AO's dict named 'comment_deadline',
    which can then be accessed in the template as `pending_ao['comment_deadline']`.

    """

    for pending_ao in pending_aos['advisory_opinions']:
        for doc in pending_ao.get('documents'):
            if doc['category'] == 'AO Request, Supplemental Material, and Extensions of Time':

                # This regex searches in the document description for a string
                # in this format:
                # "(Comments due by October 24, 2022)", case insensitive,
                # forgiving for extra spaces and 1-digit month
                pattern = re.search(r'(?i)\(\s*Comments\s*due\s*by\s*'
                                    r'(([a-z,A-Z]+)\s*\d{1,2}\s*,'
                                    r'*\s*\d{4})\s*\)',
                                    doc['description'])

                # If a match is found.
                if pattern:
                    # group(1) is the date only, as input by user.
                    # Example. "October 24, 2022"
                    display_date = pattern.group(1)
                    # rm comma
                    parseable_date = display_date.replace(',', '')
                    # `parseable_date_time` example: October 24 2022 11:59PM
                    parseable_date_time = parseable_date + ' 11:59PM'

                    # Check if `parseable_date_time` is actually parseable.
                    try:
                        datetime.datetime.strptime(parseable_date_time, '%B %d %Y %I:%M%p')
                    except ValueError:
                        # pass to avoid throwing a datetime error
                        pass
                    else:
                        # Since  `parseable_date_time` is parseable date
                        # string, parse it into a Python-readable date.
                        # Example code_date_time: 2022-10-24 23:59:00
                        code_date_time = datetime.datetime.strptime(
                            parseable_date_time, '%B %d %Y %I:%M%p')

                        # Check if `code_date_time` has not expired.
                        present = datetime.datetime.now()
                        if code_date_time > present:
                            comment_deadline = display_date

                            # Append item to currently iterated AO's dict
                            pending_ao['comment_deadline'] = comment_deadline

    return render(request, 'legal-advisory-opinions-landing.jinja', {
        'parent': 'legal',
        'result_type': 'advisory_opinions',
        'display_name': 'advisory opinions',
        'recent_aos': recent_aos['advisory_opinions'],
        'pending_aos': pending_aos['advisory_opinions'],
        'social_image_identifier': 'advisory-opinions',
    })


def advisory_opinion_page(request, ao_no):
    advisory_opinion = api_caller.load_legal_advisory_opinion(ao_no)

    if not advisory_opinion:
        raise Http404()

    final_opinion = [doc for doc in advisory_opinion['documents']
                     if doc['category'] == 'Final Opinion']
    final_opinion = final_opinion[0] if len(final_opinion) > 0 else None

    return render(request, 'legal-advisory-opinion.jinja', {
        'advisory_opinion': advisory_opinion,
        'final_opinion': final_opinion,
        'parent': 'legal',
        'social_image_identifier': 'advisory-opinions',
    })


def statutes_landing(request):
    return render(request, 'legal-statutes-landing.jinja', {
        'parent': 'legal',
        'result_type': 'statutes',
        'display_name': 'statutes',
        'social_image_identifier': 'legal',
    })


def process_mur_subjects(mur):
    """
    Process the subjects in a MUR and return a list of subject names.
    Fallback to an empty list if no subjects are found or list is empty.
    """
    if 'subjects' in mur and mur['subjects']:
        return [subject.get('subject') for subject in mur['subjects'] if subject.get('subject')]
    return []


def mur_page(request, mur_no):
    requested_mur_type = request.GET.get('mur_type', 'current')
    mur = api_caller.load_legal_mur(mur_no, requested_mur_type)

    if not mur:
        raise Http404()

    # Process MUR subjects
    mur['subject_list'] = process_mur_subjects(mur)

    return render(request, 'legal-' + mur['mur_type'] + '-mur.jinja', {
        'mur': mur,
        'parent': 'legal',
        'social_image_identifier': 'legal',
    })


def adr_page(request, adr_no):
    adr = api_caller.load_legal_adr(adr_no)

    if not adr:
        raise Http404()

    return render(request, 'legal' + '-adr.jinja', {
        'adr': adr,
        'parent': 'legal',
        'social_image_identifier': 'legal',
    })


def admin_fine_page(request, admin_fine_no):
    admin_fine = api_caller.load_legal_admin_fines(admin_fine_no)
    # If report code not found in report_type_full dict, then use report code
    report_type_full = (constants.report_type_full.get(
                        admin_fine['report_type'])
                        or admin_fine['report_type'])
    if not admin_fine:
        raise Http404()
    return render(request, 'legal' + '-admin_fine.jinja', {
        'admin_fine': admin_fine,
        'parent': 'legal',
        'social_image_identifier': 'legal',
        'report_type_full': report_type_full,
    })


# Returns a list of rulemaking docs that can receive comments, either [] or
# [{'doc_id': int, 'label': string, 'doc_comment_close_date': string},]
def rulemaking_docs_that_can_receive_comments(rm):
    comment_eligible_docs = []

    # If is_open_for_comment is false, we're done
    if rm['is_open_for_comment'] is False:
        return comment_eligible_docs

    # Fallback to rulemaking-level comment_close_date if doc-level doesn't exist or is null
    rulemaking_comment_close_date = rm.get('comment_close_date') or ''

    # Rulemaking documents are organized by presentation, starting with their document/rulemaking stage
    # so we have to loop through stages, then label groups, then the documents themselves.
    # {documents} can have different docs than {documents: [{level_2_labels: [{level_2_docs }]}]}
    for docs_stage in rm['documents']:
        if docs_stage['is_comment_eligible'] is True:
            comment_eligible_docs.append({
                'doc_id': int(docs_stage['doc_id']),
                'label': docs_stage.get('level_1_label'),
                'doc_comment_close_date': docs_stage.get('doc_comment_close_date') or rulemaking_comment_close_date,
            })

        # Get the parent label to use as fallback for sub-documents
        parent_label = docs_stage.get('level_1_label')

        for labels in docs_stage.get('level_2_labels', []):
            for doc in labels.get('level_2_docs', []):
                if doc['is_comment_eligible'] is True:
                    comment_eligible_docs.append({
                        'doc_id': int(doc['doc_id']),
                        'label': doc.get('level_1_label') or parent_label,
                        'doc_comment_close_date': doc.get('doc_comment_close_date') or rulemaking_comment_close_date,
                    })

    return comment_eligible_docs


# The single rulemaking page
def rulemaking(request, rm_no):

    rulemaking = api_caller.load_legal_rulemaking(rm_no)

    if not rm_no or not rulemaking:
        raise Http404()

    docs_that_can_receive_comments = rulemaking_docs_that_can_receive_comments(rulemaking)

    key_documents = []
    doc_type_label = ''
    for i, key_doc in enumerate(rulemaking['key_documents']):
        # Use doc_type_label unless it contains "NO TIER ENTRY" or is null
        key_doc_type_label = key_doc.get('doc_type_label', '')
        if not key_doc_type_label or 'NO TIER ENTRY' in key_doc_type_label:
            label = key_doc.get('doc_description') or key_doc.get('filename', 'Document')
        else:
            label = key_doc_type_label

        key_documents.append({
            'doc_date': key_doc['doc_date'],
            'doc_id': key_doc['doc_id'],
            'label': label,
            'url': key_doc['url'].replace('#', '%23') if key_doc.get('url') else '',
        })

    documents = []
    # The base items in 'documents' are grouped by their rulemaking stage. e.g. Notice of Avail, Commencing Doc
    for stage in rulemaking['documents']:
        new_rm_stage = {}
        new_rm_stage['doc_date'] = stage['doc_date']
        new_rm_stage['doc_id'] = stage['doc_id']

        # Label priority: doc_type_label (if valid) > doc_description > filename > level_1_label > "Document"
        # Skip doc_type_label if it contains "NO TIER ENTRY" or is null
        stage_doc_type_label = stage.get('doc_type_label', '')
        if not stage_doc_type_label or 'NO TIER ENTRY' in stage_doc_type_label:
            new_rm_stage['label'] = (
                stage.get('doc_description') or stage.get('filename')
                or stage.get('level_1_label') or 'Document'
            )
        else:
            new_rm_stage['label'] = stage_doc_type_label

        new_rm_stage['url'] = stage['url'].replace('#', '%23') if stage.get('url') else ''
        new_rm_stage['doc_description'] = stage.get('doc_description')

        for doc in docs_that_can_receive_comments:
            if doc['doc_id'] == stage['doc_id']:
                doc_type_label = stage['doc_type_label']

        # Build entity lists for display in template
        # Filter commenters separately to determine single vs. joint comment display
        new_rm_stage['doc_entities'] = []
        new_rm_stage['commenters'] = []
        for entity in stage['doc_entities']:
            new_rm_stage['doc_entities'].append({'name': entity['name'], 'role': entity['role']})
            if entity['role'] == 'Commenter':
                new_rm_stage['commenters'].append({'name': entity['name'], 'role': entity['role']})

        # Get the parent label to use as fallback for sub-documents
        parent_stage_label = stage.get('level_1_label')

        new_rm_stage['secondary_docs'] = []
        for type in stage['level_2_labels']:
            sub_doc = {}
            sub_doc['label'] = type['level_2_label']
            sub_doc['documents'] = []
            for doc in type['level_2_docs']:
                new_sub_doc = {}
                new_sub_doc['doc_date'] = doc['doc_date']
                new_sub_doc['doc_id'] = doc['doc_id']

                # Label priority: doc_type_label (if valid):
                # doc_description > filename > level_1_label > parent_stage_label > "Document"
                # Skip doc_type_label if it contains "NO TIER ENTRY" or is null
                doc_type_label_value = doc.get('doc_type_label', '')
                if not doc_type_label_value or 'NO TIER ENTRY' in doc_type_label_value:
                    new_sub_doc['label'] = (
                        doc.get('doc_description') or doc.get('filename')
                        or doc.get('level_1_label') or parent_stage_label or 'Document'
                    )
                else:
                    new_sub_doc['label'] = doc_type_label_value

                new_sub_doc['url'] = doc['url'].replace('#', '%23') if doc.get('url') else ''
                new_sub_doc['doc_description'] = doc.get('doc_description')

                # Build entity lists for display in template
                # Filter commenters separately to determine single vs. joint comment display
                new_sub_doc['doc_entities'] = []
                new_sub_doc['commenters'] = []
                for entity in doc['doc_entities']:
                    new_sub_doc['doc_entities'].append({'name': entity['name'], 'role': entity['role']})
                    if entity['role'] == 'Commenter':
                        new_sub_doc['commenters'].append({'name': entity['name'], 'role': entity['role']})

                sub_doc['documents'].append(new_sub_doc)

            new_rm_stage['secondary_docs'].append(sub_doc)

        documents.append(new_rm_stage)

    # Process Press & Public Guidance documents (doc_category_id=8)
    press_public_guidance_documents = []
    # Process other no-tier documents (not doc_category_id=8) for "Other" category
    other_no_tier_documents = []
    if 'no_tier_documents' in rulemaking:
        for doc in rulemaking['no_tier_documents']:
            # Skip documents without a URL
            if not doc.get('url'):
                continue

            if str(doc.get('doc_category_id')) == '8':
                # Use doc_description as label, fallback to filename
                label = doc.get('doc_description') or doc.get('filename', 'Document')
                press_public_guidance_documents.append({
                    'doc_id': doc['doc_id'],
                    'label': label,
                    'url': doc['url'].replace('#', '%23'),
                    'doc_date': doc.get('doc_date'),
                })
            else:
                # Other no-tier documents (not category 8)
                # Use doc_type_label unless it contains "NO TIER ENTRY" or is null
                doc_type_label = doc.get('doc_type_label', '')
                if not doc_type_label or 'NO TIER ENTRY' in doc_type_label:
                    label = doc.get('doc_description') or doc.get('filename', 'Document')
                else:
                    label = doc_type_label
                other_no_tier_documents.append({
                    'doc_id': doc['doc_id'],
                    'label': label,
                    'url': doc['url'].replace('#', '%23'),
                    'doc_date': doc.get('doc_date'),
                    'doc_entities': doc.get('doc_entities', []),
                })

    # Add "Other" category to documents list if there are other no-tier documents
    if other_no_tier_documents:
        other_category = {
            'doc_date': None,
            'doc_id': None,
            'label': 'Other',
            'url': '',
            'doc_entities': [],
            'secondary_docs': [{
                'label': '',
                'documents': other_no_tier_documents
            }]
        }
        documents.append(other_category)

    return render(request, 'rulemaking.jinja', {
        'docs_that_can_receive_comments': docs_that_can_receive_comments,
        'documents': documents,
        'key_documents': key_documents,
        'press_public_guidance_documents': press_public_guidance_documents,
        'rm_entities': rulemaking['rm_entities'],
        'rm_name': rulemaking['rm_name'],
        'rm_no': rulemaking['rm_no'],
        'rm_number': rulemaking['rm_number'],
        'doc_type_label': doc_type_label,
        'parent': 'legal',
        'social_image_identifier': 'legal',
        'open_to_testify_in_person': rulemaking.get('testify_flg', False),
    })


def rulemaking_add_comments(request, rm_no, doc_id):
    """
    Data for the rulemaking commenting interface
    """
    if not rm_no:
        raise Http404()

    rulemaking = api_caller.load_legal_rulemaking(rm_no)

    # If load_legal_rulemaking returned [], there was an error
    if rulemaking == []:
        raise Http404()

    # Which docs can receive comments, and is this doc one of them?
    docs_that_can_receive_comments = rulemaking_docs_that_can_receive_comments(rulemaking)
    requested_doc_can_receive_comments = False
    for item in docs_that_can_receive_comments:
        if int(item['doc_id']) == int(doc_id):
            requested_doc_can_receive_comments = True

    # If this doc can't receive comments, throw a 410
    if requested_doc_can_receive_comments is False:
        return HttpResponseGone()

    # Find the document that is receiving these comments from the documents array.
    # This will be used for doc_id, doc_type_label, and doc_url
    doc_receiving_comments = {'doc_type_label': '', 'url': ''}

    # Search in documents array for documents that can receive comments
    for docs_stage in rulemaking.get('documents', []):
        if int(docs_stage.get('doc_id', 0)) == int(doc_id):
            doc_receiving_comments = docs_stage
            break
        # Also check level_2_docs
        for labels in docs_stage.get('level_2_labels', []):
            for doc in labels.get('level_2_docs', []):
                if int(doc.get('doc_id', 0)) == int(doc_id):
                    doc_receiving_comments = doc
                    break
            if doc_receiving_comments.get('doc_type_label') or doc_receiving_comments.get('url'):
                break
        if doc_receiving_comments.get('doc_type_label') or doc_receiving_comments.get('url'):
            break

    return render(request, 'rulemaking-commenting.jinja', {
        'can_receive_comments': requested_doc_can_receive_comments,
        'description': rulemaking['description'],
        'rm_id': rulemaking['rm_id'],
        'rm_name': rulemaking['rm_name'],
        'rm_no': rulemaking['rm_no'],
        'rm_number': rulemaking['rm_number'],
        'rm_title': rulemaking['title'],
        'doc_id': doc_id,
        'doc_type_label': doc_receiving_comments['doc_type_label'],
        'doc_url': doc_receiving_comments['url'],
        'parent': 'legal',
        'social_image_identifier': 'legal',
        'open_to_testify_in_person': rulemaking.get('testify_flg', False),
    })


def legal_search(request):
    original_query = request.GET.get('search', '')
    updated_ecfr_query_string = regulations.transform_ecfr_query_string(original_query)
    result_type = request.GET.get('search_type', 'all')
    results = {}
    legal_search_error, legal_search_error_fields = validate_legal_search_query(original_query)
    if legal_search_error:
        return render(request, 'legal-search-results.jinja', {
            'parent': 'legal',
            'query': '',
            'q_proximities': None,
            'results': results,
            'result_type': result_type,
            'category_order': get_legal_category_order(results, result_type),
            'legal_search_error': legal_search_error,
            'legal_search_error_fields': legal_search_error_fields,
            'social_image_identifier': 'legal',
        }, status=400)

    query, query_exclude = parse_query(original_query)

    # Only hit the API if there's an actual query
    if original_query:
        results = api_caller.load_legal_search_results(query, query_exclude, result_type, limit=3)

        # Only search regulations if result_type is all or regulations
        if result_type == 'all' or result_type == 'regulations':
            ecfr_results = ecfr_caller.fetch_ecfr_data(updated_ecfr_query_string, limit=3, page=1)
            ecfr_results = ecfr_results or {}
            results['regulations'] = regulations.format_ecfr_regulation_results(
                ecfr_results,
                include_part_highlight=True,
            )
            results['total_regulations'] = ecfr_results.get('meta', {}).get('total_count', 0)
            results['regulations_returned'] = ('3' if results['total_regulations'] > 3
                                               else results['total_regulations'])
            if ecfr_results.get('error'):
                results['regulations_error'] = ecfr_results.get('error_message')

        if result_type == 'all' or result_type == 'rulemakings':
            filters = {}
            url = '/rulemaking/search/'
            filters['q'] = query
            filters['q_exclude'] = query_exclude
            filters['hits_returned'] = 3
            filters['from_hit'] = 0
            response = api_caller._call_legal_api(url, **filters)
            # Only set results if the response has the expected keys
            if 'rulemakings' in response and 'total_rulemakings' in response:
                # Encode # characters in document URLs to prevent URL bucket issues
                rulemakings = response['rulemakings']
                for rulemaking in rulemakings:
                    if 'documents' in rulemaking:
                        for document in rulemaking['documents']:
                            if 'url' in document and document['url']:
                                document['url'] = document['url'].replace('#', '%23')
                            # Process level 2 documents
                            if 'level_2_labels' in document:
                                for label in document['level_2_labels']:
                                    if 'level_2_docs' in label:
                                        for l2_doc in label['level_2_docs']:
                                            if 'url' in l2_doc and l2_doc['url']:
                                                l2_doc['url'] = l2_doc['url'].replace('#', '%23')

                results['rulemakings'] = rulemakings
                results['total_rulemakings'] = response['total_rulemakings']
                results['rulemakings_returned'] = ('3' if results['total_rulemakings'] > 3
                                                   else results['total_rulemakings'])

    return render(request, 'legal-search-results.jinja', {
        'parent': 'legal',
        'query': original_query,
        'q_proximities': None,
        'results': results,
        'result_type': result_type,
        'category_order': get_legal_category_order(results, result_type),
        'social_image_identifier': 'legal',
    })


def legal_doc_search_ao(request):
    # If there are no params passed, default to Final Opinions
    if len(request.GET) == 0:
        return redirect('/data/legal/search/advisory-opinions/?ao_doc_category_id=F')

    results = {}
    original_query = request.GET.get('search', '')
    offset = request.GET.get('offset', 0)
    limit = request.GET.get('limit', 20)
    sort = request.GET.get('sort', '')
    ao_no = request.GET.getlist('ao_no', [])
    ao_requestor = request.GET.get('ao_requestor', '')
    ao_is_pending = request.GET.get('ao_is_pending', '')
    ao_min_issue_date = request.GET.get('ao_min_issue_date', '')
    ao_max_issue_date = request.GET.get('ao_max_issue_date', '')
    ao_min_request_date = request.GET.get('ao_min_request_date', '')
    ao_max_request_date = request.GET.get('ao_max_request_date', '')
    ao_entity_name = request.GET.get('ao_entity_name', '')
    ao_doc_category_ids = request.GET.getlist('ao_doc_category_id', [])
    ao_requestor_type_ids = request.GET.getlist('ao_requestor_type', [])
    ao_regulatory_citation = request.GET.get('ao_regulatory_citation', '')
    ao_statutory_citation = request.GET.get('ao_statutory_citation', '')
    ao_citation_require_all = request.GET.get('ao_citation_require_all', '')
    ao_year = request.GET.get('ao_year', '')
    q_proximities = request.GET.getlist('q_proximity', [])
    max_gaps = request.GET.get('max_gaps', '')

    # Define AO document categories dictionary
    ao_document_categories = {
        'F': 'Final Opinion',
        'V': 'Votes',
        'D': 'Draft Documents',
        'R': 'AO Request, Supplemental Material, and Extensions of Time',
        'W': 'Withdrawal of Request',
        'C': 'Comments and Ex parte Communications',
        'S': 'Commissioner Statements'
    }

    # Define AO requestor types dictionary
    ao_requestor_types = {
        # '0': 'Any',
        '1': 'Federal candidate/candidate committee/officeholder',
        '2': 'Publicly funded candidates/committees',
        '3': 'Party committee, national',
        '4': 'Party committee, state or local',
        '5': 'Nonconnected political committee',
        '6': 'Separate segregated fund',
        '7': 'Labor Organization',
        '8': 'Trade Association',
        '9': 'Membership Organization, Cooperative, Corporation W/O Capital Stock',
        '10': 'Corporation (including LLCs electing corporate status)',
        '11': 'Partnership (including LLCs electing partnership status)',
        '12': 'Governmental entity',
        '13': 'Research/Public Interest/Educational Institution',
        '14': 'Law Firm',
        '15': 'Individual',
        '16': 'Other',
    }

    # Possible values for the ao_year filter
    # We want 1975+ but not the future, so limit the range to > 1974
    ao_year_opts = {year: year for year in range(datetime.datetime.now().year, 1974, -1)}

    # Return the selected document category name
    ao_document_category_names = [ao_document_categories.get(id) for id in ao_doc_category_ids]

    # Return the selected requestor type name, when "Any" is selected, clear the value
    ao_requestor_type_names = [ao_requestor_types.get(id) for id in ao_requestor_type_ids if id != 0]

    # For Javascript
    context_vars = {
        'sort': sort,
        'sortType': sort.replace('-', '')
    }

    legal_search_error, legal_search_error_fields = validate_legal_search_query(original_query, q_proximities)
    if legal_search_error:
        query = ''
        results = {
            'advisory_opinions': [],
            'advisory_opinions_returned': 0,
            'limit': limit,
            'offset': offset,
            'total_advisory_opinions': 0,
            'total_all': 0,
        }
    else:
        query, query_exclude = parse_query(original_query)

        # Call the function and unpack its return values
        results = api_caller.load_legal_search_results(
            query,
            query_exclude,
            'advisory_opinions',
            offset=offset,
            limit=limit,
            ao_no=ao_no,
            sort=sort,
            ao_requestor=ao_requestor,
            ao_requestor_type=ao_requestor_type_ids,
            ao_is_pending=ao_is_pending,
            ao_min_issue_date=ao_min_issue_date,
            ao_max_issue_date=ao_max_issue_date,
            ao_min_request_date=ao_min_request_date,
            ao_max_request_date=ao_max_request_date,
            ao_entity_name=ao_entity_name,
            ao_doc_category_id=ao_doc_category_ids,
            ao_regulatory_citation=ao_regulatory_citation,
            ao_statutory_citation=ao_statutory_citation,
            ao_citation_require_all=ao_citation_require_all,
            ao_year=ao_year,
            max_gaps=max_gaps,
            q_proximity=q_proximities,
        )

        for ao in results['advisory_opinions']:
            for index, doc in enumerate(ao['documents']):
                # Checks if the selected document category filters matching the document categories
                doc['category_match'] = str(doc['ao_doc_category_id']) in ao_doc_category_ids
                # Checks for document keyword text match
                doc['text_match'] = str(index) in ao['document_highlights']

    return render(request, 'legal-search-results-advisory_opinions.jinja', {
        'parent': 'legal',
        'results': results,
        'ao_document_categories': ao_document_categories,
        'result_type': 'advisory_opinions',
        'ao_no': ao_no,
        'sort': sort,
        'context_vars': context_vars,
        'ao_requestor': ao_requestor,
        'ao_requestor_types': ao_requestor_types,
        'ao_is_pending': ao_is_pending,
        'ao_min_issue_date': ao_min_issue_date,
        'ao_max_issue_date': ao_max_issue_date,
        'ao_min_request_date': ao_min_request_date,
        'ao_max_request_date': ao_max_request_date,
        'ao_entity_name': ao_entity_name,
        'query': query,
        'ao_regulatory_citation': ao_regulatory_citation,
        'ao_statutory_citation': ao_statutory_citation,
        'ao_citation_require_all': ao_citation_require_all,
        'category_order': get_legal_category_order(results, 'advisory_opinions'),
        'max_gaps': max_gaps,
        'q_proximities': [] if legal_search_error else q_proximities,
        'social_image_identifier': 'legal',
        'selected_ao_doc_category_ids': ao_doc_category_ids,
        'selected_ao_doc_category_names': ao_document_category_names,
        'selected_ao_requestor_type_ids': ao_requestor_type_ids,
        'selected_ao_requestor_type_names': ao_requestor_type_names,
        'ao_year': ao_year,
        'ao_year_opts': ao_year_opts,
        'legal_search_error': legal_search_error,
        'legal_search_error_fields': legal_search_error_fields,
        'is_loading': True,  # Indicate that the page is loading initially
    }, status=400 if legal_search_error else 200)


def legal_doc_search_mur(request):
    original_query = request.GET.get('search', '')
    offset = request.GET.get('offset', 0)
    limit = request.GET.get('limit', 20)
    case_no = request.GET.get('case_no', '')
    sort = request.GET.get('sort', '')
    case_min_penalty_amount = request.GET.get('case_min_penalty_amount', '')
    case_max_penalty_amount = request.GET.get('case_max_penalty_amount', '')
    case_respondents = request.GET.get('case_respondents', '')
    case_min_document_date = request.GET.get('case_min_document_date', '')
    case_max_document_date = request.GET.get('case_max_document_date', '')
    case_min_open_date = request.GET.get('case_min_open_date', '')
    case_max_open_date = request.GET.get('case_max_open_date', '')
    case_min_close_date = request.GET.get('case_min_close_date', '')
    case_max_close_date = request.GET.get('case_max_close_date', '')
    case_doc_category_ids = request.GET.getlist('case_doc_category_id', [])
    mur_disposition_category_ids = request.GET.getlist('mur_disposition_category_id', [])
    case_citation_require_all = request.GET.get('case_citation_require_all', '')
    case_regulatory_citation = request.GET.getlist('case_regulatory_citation', [])
    case_statutory_citation = request.GET.getlist('case_statutory_citation', [])
    primary_subject_id = request.GET.get('primary_subject_id', '')
    secondary_subject_id = request.GET.get('secondary_subject_id', '')
    q_proximities = request.GET.getlist('q_proximity', [])
    max_gaps = request.GET.get('max_gaps', '0')

    # For JS sorting
    sort_dir = ('descending' if sort == '-case_no' or sort == '' or
                sort == 'null' else 'ascending')
    sort_dir_option = 'descending' if sort_dir == 'ascending' else 'ascending'
    sort_class = sort_dir[0:-6]

    # Define MUR document categories dictionary
    mur_document_categories = {
        '1': 'Conciliation and Settlement Agreements',
        '2': 'Complaint, Responses, Designation of Counsel and Extensions of Time',
        '3': 'General Counsel Reports, Briefs, Notifications and Responses',
        '4': 'Certifications',
        '5': 'Civil Penalties, Disgorgements and Other Payments',
        '6': 'Statements of Reasons'
    }

    # Return the selected document category name
    mur_document_category_names = [mur_document_categories.get(id) for id in case_doc_category_ids]

    # mur_disposition_category_id variables:
    # Dropdown options
    mur_disposition_category_ids_display = constants.mur_disposition_category_ids
    # Suggested items above dropdown
    suggested_mur_disposition_category_ids = constants.suggested_mur_disposition_category_ids
    # Combine the dropdown options and suggested for the full list
    mur_disposition_category_ids_list = {
        **mur_disposition_category_ids_display,
        **suggested_mur_disposition_category_ids
    }
    # Get list of selected names
    selected_mur_disposition_names = [mur_disposition_category_ids_list.get(id) for id in mur_disposition_category_ids]

    # Get primary_subject_id_name from dict
    primary_subject_id_name = constants.primary_subject_ids.get(primary_subject_id, '')
    secondary_subject_ids = constants.secondary_subject_ids

    def get_secondary_subject_name(id):
        for key in secondary_subject_ids:
            if id in secondary_subject_ids[key]:
                return secondary_subject_ids[key][id]
    secondary_subject_id_name = get_secondary_subject_name(secondary_subject_id)

    # For Javascript
    context_vars = {
        'result_type': 'murs',
        'mur_disposition_category_id': mur_disposition_category_ids,
        'primary_subject_id': primary_subject_id,
        'secondary_subject_id': secondary_subject_id,
        'secondary_subject_ids': secondary_subject_ids,
    }
    legal_search_error, legal_search_error_fields = validate_legal_search_query(original_query, q_proximities)
    if legal_search_error:
        results = {
            'limit': limit,
            'murs': [],
            'murs_returned': 0,
            'offset': offset,
            'total_all': 0,
            'total_murs': 0,
        }
    else:
        query, query_exclude = parse_query(original_query)

        # Call the function and unpack its return values
        results = api_caller.load_legal_search_results(
            query,
            query_exclude,
            'murs',
            offset=offset,
            limit=limit,
            case_no=case_no,
            sort=sort,
            case_citation_require_all=case_citation_require_all,
            case_doc_category_id=case_doc_category_ids,
            case_max_close_date=case_max_close_date,
            case_max_document_date=case_max_document_date,
            case_max_open_date=case_max_open_date,
            case_max_penalty_amount=case_max_penalty_amount,
            case_min_close_date=case_min_close_date,
            case_min_document_date=case_min_document_date,
            case_min_open_date=case_min_open_date,
            case_min_penalty_amount=case_min_penalty_amount,
            case_regulatory_citation=case_regulatory_citation,
            case_respondents=case_respondents,
            case_statutory_citation=case_statutory_citation,
            mur_disposition_category_id=mur_disposition_category_ids,
            primary_subject_id=primary_subject_id,
            secondary_subject_id=secondary_subject_id,
            q_proximity=q_proximities,
            max_gaps=max_gaps,
        )

        for mur in results['murs']:
            # Process MUR subjects
            mur['subject_list'] = process_mur_subjects(mur)

            for index, doc in enumerate(mur['documents']):
                # Checks if the selected document category filters matching the document categories
                doc['category_match'] = (
                    mur['mur_type'] != 'archived' and str(doc['doc_order_id']) in case_doc_category_ids
                )
                # Checks for document keyword text match
                doc['text_match'] = str(index) in mur['document_highlights']

    return render(request, 'legal-search-results-murs.jinja', {
        'parent': 'legal',
        'results': results,
        'mur_document_categories': mur_document_categories,
        'result_type': 'murs',
        'case_no': case_no,
        'sort': sort,
        'sort_dir': sort_dir,
        'sort_dir_option': sort_dir_option,
        'sort_class': sort_class,
        'case_respondents': case_respondents,
        'case_min_penalty_amount': case_min_penalty_amount,
        'case_max_penalty_amount': case_max_penalty_amount,
        'case_min_document_date': case_min_document_date,
        'case_max_document_date': case_max_document_date,
        'case_min_open_date': case_min_open_date,
        'case_max_open_date': case_max_open_date,
        'case_min_close_date': case_min_close_date,
        'case_max_close_date': case_max_close_date,
        'query': '' if legal_search_error else original_query,
        'ARCHIVED_MUR_EXCEPTION': constants.ARCHIVED_MUR_EXCEPTION,
        'social_image_identifier': 'legal',
        'selected_doc_category_ids': case_doc_category_ids,
        'selected_doc_category_names': mur_document_category_names,
        'mur_disposition_category_ids': mur_disposition_category_ids,
        'selected_mur_disposition_names': selected_mur_disposition_names,
        'mur_disposition_category_ids_display': mur_disposition_category_ids_display,
        'suggested_mur_disposition_category_ids': suggested_mur_disposition_category_ids,
        'primary_subject_id': primary_subject_id,
        'secondary_subject_id': secondary_subject_id,
        'primary_subject_id_name': primary_subject_id_name,
        'secondary_subject_id_name': secondary_subject_id_name,
        'is_loading': True,  # Indicate that the page is loading initially
        'context_vars': context_vars,
        'case_citation_require_all': case_citation_require_all,
        'case_regulatory_citation': case_regulatory_citation,
        'case_statutory_citation': case_statutory_citation,
        'q_proximities': [] if legal_search_error else q_proximities,
        'max_gaps': max_gaps,
        'legal_search_error': legal_search_error,
        'legal_search_error_fields': legal_search_error_fields,
    }, status=400 if legal_search_error else 200)


def legal_doc_search_adr(request):
    results = {}
    original_query = request.GET.get('search', '')
    offset = request.GET.get('offset', 0)
    limit = request.GET.get('limit', 20)
    case_no = request.GET.get('case_no', '')
    case_respondents = request.GET.get('case_respondents', '')
    case_min_penalty_amount = request.GET.get('case_min_penalty_amount', '')
    case_max_penalty_amount = request.GET.get('case_max_penalty_amount', '')
    case_min_document_date = request.GET.get('case_min_document_date', '')
    case_max_document_date = request.GET.get('case_max_document_date', '')
    case_min_open_date = request.GET.get('case_min_open_date', '')
    case_max_open_date = request.GET.get('case_max_open_date', '')
    case_min_close_date = request.GET.get('case_min_close_date', '')
    case_max_close_date = request.GET.get('case_max_close_date', '')
    case_doc_category_ids = request.GET.getlist('case_doc_category_id', [])
    q_proximities = request.GET.getlist('q_proximity', [])
    max_gaps = request.GET.get('max_gaps', '0')

    # Define ADR document categories dictionary
    adr_document_categories = {
        '1001': 'Settlement Agreements',
        '1002': 'Complaint, Responses, Designation of Counsel and Extensions of Time',
        '1003': 'ADR Memoranda, Notifications and Responses',
        '1004': 'Certifications',
        '1005': 'Civil Penalties, Disgorgements, Other Payments and Letters of Compliance',
        '1006': 'Statements of Reasons'
    }

    # Return the selected document category name
    adr_document_category_names = [adr_document_categories.get(id) for id in case_doc_category_ids]
    legal_search_error, legal_search_error_fields = validate_legal_search_query(original_query, q_proximities)
    if legal_search_error:
        results = {
            'adrs': [],
            'adrs_returned': 0,
            'limit': limit,
            'offset': offset,
            'total_adrs': 0,
            'total_all': 0,
        }
    else:
        query, query_exclude = parse_query(original_query)

        results = api_caller.load_legal_search_results(
            query,
            query_exclude,
            'adrs',
            offset=offset,
            limit=limit,
            case_no=case_no,
            case_respondents=case_respondents,
            case_min_penalty_amount=case_min_penalty_amount,
            case_max_penalty_amount=case_max_penalty_amount,
            case_min_document_date=case_min_document_date,
            case_max_document_date=case_max_document_date,
            case_min_open_date=case_min_open_date,
            case_max_open_date=case_max_open_date,
            case_min_close_date=case_min_close_date,
            case_max_close_date=case_max_close_date,
            case_doc_category_id=case_doc_category_ids,
            q_proximity=q_proximities,
            max_gaps=max_gaps,
        )

        for adr in results['adrs']:
            for index, doc in enumerate(adr['documents']):
                # Checks if the selected document category filters matching the document categories
                doc['category_match'] = str(doc['doc_order_id']) in case_doc_category_ids
                # Checks for document keyword text match
                doc['text_match'] = str(index) in adr['document_highlights']

    return render(request, 'legal-search-results-adrs.jinja', {
        'parent': 'legal',
        'results': results,
        'adr_document_categories': adr_document_categories,
        'result_type': 'adrs',
        'case_no': case_no,
        'case_respondents': case_respondents,
        'case_min_penalty_amount': case_min_penalty_amount,
        'case_max_penalty_amount': case_max_penalty_amount,
        'case_min_document_date': case_min_document_date,
        'case_max_document_date': case_max_document_date,
        'case_min_open_date': case_min_open_date,
        'case_max_open_date': case_max_open_date,
        'case_min_close_date': case_min_close_date,
        'case_max_close_date': case_max_close_date,
        'query': '' if legal_search_error else original_query,
        'social_image_identifier': 'legal',
        'selected_doc_category_ids': case_doc_category_ids,
        'selected_doc_category_names': adr_document_category_names,
        'is_loading': True,  # Indicate that the page is loading initially
        'q_proximities': [] if legal_search_error else q_proximities,
        'max_gaps': max_gaps,
        'legal_search_error': legal_search_error,
        'legal_search_error_fields': legal_search_error_fields,
    }, status=400 if legal_search_error else 200)


def legal_doc_search_af(request):
    results = {}
    original_query = request.GET.get('search', '')
    offset = request.GET.get('offset', 0)
    limit = request.GET.get('limit', 20)
    case_no = request.GET.get('case_no', '')
    af_name = request.GET.get('af_name', '')
    case_min_penalty_amount = request.GET.get('case_min_penalty_amount', '')
    case_max_penalty_amount = request.GET.get('case_max_penalty_amount', '')
    case_min_document_date = request.GET.get('case_min_document_date', '')
    case_max_document_date = request.GET.get('case_max_document_date', '')
    q_proximities = request.GET.getlist('q_proximity', [])
    max_gaps = request.GET.get('max_gaps', '0')
    legal_search_error, legal_search_error_fields = validate_legal_search_query(original_query, q_proximities)
    if legal_search_error:
        results = {
            'admin_fines': [],
            'admin_fines_returned': 0,
            'limit': limit,
            'offset': offset,
            'total_admin_fines': 0,
            'total_all': 0,
        }
    else:
        query, query_exclude = parse_query(original_query)

        results = api_caller.load_legal_search_results(
            query,
            query_exclude,
            'admin_fines',
            offset=offset,
            limit=limit,
            case_no=case_no,
            af_name=af_name,
            case_min_penalty_amount=case_min_penalty_amount,
            case_max_penalty_amount=case_max_penalty_amount,
            case_min_document_date=case_min_document_date,
            case_max_document_date=case_max_document_date,
            q_proximity=q_proximities,
            max_gaps=max_gaps,

        )
        for af in results['admin_fines']:
            for index, doc in enumerate(af['documents']):
                # Checks for document keyword text match
                doc['text_match'] = str(index) in af['document_highlights']

    return render(request, 'legal-search-results-afs.jinja', {
        'parent': 'legal',
        'results': results,
        'result_type': 'admin_fines',
        'case_no': case_no,
        'af_name': af_name,
        'case_min_document_date': case_min_document_date,
        'case_max_document_date': case_max_document_date,
        'case_min_penalty_amount': case_min_penalty_amount,
        'case_max_penalty_amount': case_max_penalty_amount,
        'query': '' if legal_search_error else original_query,
        'social_image_identifier': 'legal',
        'is_loading': True,  # Indicate that the page is loading initially

        'q_proximities': [] if legal_search_error else q_proximities,
        'max_gaps': max_gaps,
        'legal_search_error': legal_search_error,
        'legal_search_error_fields': legal_search_error_fields,
    }, status=400 if legal_search_error else 200)


def legal_doc_search_regulations(request):
    results = {}
    query = request.GET.get('search', '')
    ao_number_input = request.GET.get('ao_number', '')
    mur_number_input = request.GET.get('mur_number', '')
    ao_number = regulations.normalize_ao_number(ao_number_input)
    mur_number = regulations.normalize_mur_number(mur_number_input)
    regulations_api_error = None
    ecfr_snapshot = None
    citation_lookup = None
    # Keyword, AO, and MUR searches are separate modes.
    search_inputs = {
        'search': query,
        'ao_number': ao_number_input,
        'mur_number': mur_number_input,
    }
    active_searches = [name for name, value in search_inputs.items() if value]
    has_conflicting_filters = len(active_searches) > 1
    search_mode = active_searches[0] if len(active_searches) == 1 else None
    is_browse = not active_searches
    legal_search_error, legal_search_error_fields = validate_legal_search_query(query)
    if has_conflicting_filters:
        legal_search_error = 'Search by regulation keyword, AO number, or MUR number.'
        legal_search_error_fields = active_searches
    elif search_mode == 'ao_number' and not ao_number:
        legal_search_error = 'Enter an AO number in YYYY-NN format.'
        legal_search_error_fields = ['ao_number']
    elif search_mode == 'mur_number' and not mur_number:
        legal_search_error = 'Enter a MUR number using numbers only.'
        legal_search_error_fields = ['mur_number']
    if legal_search_error:
        results = {'regulations': [], 'total_all': 0}
        current_page = 1
        total_pages = 0
        total_count = 0
    elif search_mode in ('ao_number', 'mur_number'):
        if search_mode == 'ao_number':
            result_key = 'advisory_opinions'
            document_number = ao_number
            number_field = 'ao_no'
            formatter = regulations.format_ao_regulation_results
            api_filters = {'ao_no': ao_number, 'ao_doc_category_id': 'F'}
            citation_lookup = {
                'label': f'AO {ao_number}',
                'url': f'/data/legal/advisory-opinions/{ao_number}/',
            }
            unavailable_message = 'AO citations are temporarily unavailable. Please try again.'
        else:
            result_key = 'murs'
            document_number = mur_number
            number_field = 'no'
            formatter = regulations.format_mur_regulation_results
            api_filters = {'case_no': mur_number}
            citation_lookup = {
                'label': f'MUR #{mur_number}',
                'url': f'/data/legal/matter-under-review/{mur_number}/',
            }
            unavailable_message = 'MUR citations are temporarily unavailable. Please try again.'

        citation_lookup['document'] = None
        legal_results = api_caller.load_legal_search_results(
            '', query_type=result_key, offset=0, limit=20, **api_filters,
        )
        if result_key not in legal_results:
            regulations_api_error = unavailable_message
            regulation_results = []
        else:
            # Keep exact matches if the upstream number search is broader.
            matching_documents = [
                document for document in legal_results[result_key]
                if str(document.get(number_field)) == document_number
            ]
            citation_lookup['document'] = (
                matching_documents[0] if matching_documents else None
            )
            descriptions = {}
            if matching_documents:
                structure = ecfr_caller.fetch_ecfr_structure()
                ecfr_snapshot = structure.get('snapshot')
                if not structure.get('error'):
                    descriptions = regulations.ecfr_section_descriptions(
                        structure
                    )
            regulation_results = formatter(matching_documents, descriptions)

        return_context = regulations.regulation_return_context(request, from_search=True)
        for regulation in regulation_results:
            regulation['url'] = regulations.append_return_context(
                regulation['url'], return_context,
            )
        results['regulations'] = regulation_results
        results['total_all'] = len(regulation_results)
        current_page = 1
        total_pages = 1 if regulation_results else 0
        total_count = len(regulation_results)
    elif is_browse:
        structure = ecfr_caller.fetch_ecfr_structure()
        ecfr_snapshot = structure.get('snapshot')
        regulation_parts = regulations.format_ecfr_regulation_parts(structure)
        return_context = regulations.regulation_return_context(request, from_search=True)
        for part in regulation_parts:
            part['url'] = regulations.append_return_context(
                part['url'],
                return_context,
            )
        current_page = 1
        total_pages = 1 if regulation_parts else 0
        total_count = len(regulation_parts)
        if structure.get('error'):
            regulations_api_error = structure.get('error_message')
        results['regulation_parts'] = regulation_parts
        results['regulation_chapter'] = regulations.find_ecfr_node(structure, 'chapter', 'I')
        results['total_all'] = total_count
    else:
        page = request.GET.get('page', 1)
        updated_ecfr_query_string = regulations.transform_ecfr_query_string(query)
        ecfr_results = ecfr_caller.fetch_ecfr_data(updated_ecfr_query_string,
                                                   page=page)
        ecfr_results = ecfr_results or {}
        meta = ecfr_results.get('meta', {})

        regulation_results = regulations.format_ecfr_regulation_results(ecfr_results)
        current_page = meta.get('current_page', 1)
        total_pages = meta.get('total_pages', 0)
        total_count = meta.get('total_count', 0)
        if ecfr_results.get('error'):
            regulations_api_error = ecfr_results.get('error_message')
        results['regulations'] = regulation_results
        return_context = regulations.regulation_return_context(request, from_search=True)
        for regulation in regulation_results:
            regulation['url'] = regulations.append_return_context(
                regulation['url'],
                return_context,
            )
        results['total_all'] = total_count

    try:
        current_page = int(current_page)
    except (TypeError, ValueError):
        current_page = 1
    try:
        total_pages = int(total_pages)
    except (TypeError, ValueError):
        total_pages = 0
    try:
        total_count = int(total_count)
    except (TypeError, ValueError):
        total_count = 0
    pagination = {
        'start': ((current_page - 1) * 20) + 1 if total_count else 0,
        'end': min(current_page * 20, total_count),
        'pages': list(range(
            max(1, current_page - 2),
            min(total_pages, current_page + 2) + 1,
        )),
        'previous_url': (
            regulations.regulation_search_page_url(request, current_page - 1)
            if current_page > 1 else None
        ),
        'next_url': (
            regulations.regulation_search_page_url(request, current_page + 1)
            if current_page < total_pages else None
        ),
    }
    pagination['page_urls'] = {
        page: regulations.regulation_search_page_url(request, page)
        for page in pagination['pages']
    }

    filter_tags = []
    if not legal_search_error and search_mode:
        labels = {
            'search': query,
            'ao_number': f'AO {ao_number}',
            'mur_number': f'MUR #{mur_number}',
        }
        label = labels[search_mode]
        citation_document = citation_lookup.get('document') if citation_lookup else None
        if citation_document and citation_document.get('name'):
            label += f" - {citation_document['name']}"
        filter_tags.append({
            'category': search_mode,
            'label': label,
            'remove_url': (
                f"{reverse('legal-search-regulations')}"
                '?search_type=regulations#results-regulations'
            ),
        })

    return render(request, 'legal-search-results-regulations.jinja', {
        'parent': 'legal',
        'results': results,
        'current_page': current_page,
        'total_pages': total_pages,
        'total_count': total_count,
        'limit': 20,
        'result_type': 'regulations',
        'query': query if has_conflicting_filters else (
            '' if legal_search_error or search_mode != 'search' else query
        ),
        'ao_number': ao_number,
        'ao_number_input': ao_number_input,
        'mur_number': mur_number,
        'mur_number_input': mur_number_input,
        'citation_lookup': citation_lookup,
        'regulation_search_method': search_mode or (active_searches[0] if active_searches else None),
        'is_browse': is_browse,
        'legal_search_error': legal_search_error,
        'legal_search_error_fields': legal_search_error_fields,
        'regulations_api_error': regulations_api_error,
        'ecfr_snapshot': ecfr_snapshot,
        'filter_tags': filter_tags,
        'social_image_identifier': 'legal',
        'pagination': pagination,
    }, status=400 if legal_search_error else 503 if regulations_api_error else 200)


def legal_doc_search_statutes(request):
    original_query = request.GET.get('search', '')
    results = {}
    offset = request.GET.get('offset', 0)
    legal_search_error, legal_search_error_fields = validate_legal_search_query(original_query)
    if legal_search_error:
        results = {
            'limit': 20,
            'offset': offset,
            'statutes': [],
            'statutes_returned': 0,
            'total_all': 0,
            'total_statutes': 0,
        }
    else:
        query, query_exclude = parse_query(original_query)

        results = api_caller.load_legal_search_results(
                query,
                query_exclude,
                'statutes',
                offset=offset,
            )

    return render(request, 'legal-search-results-statutes.jinja', {
        'parent': 'legal',
        'results': results,
        'result_type': 'statutes',
        'query': '' if legal_search_error else original_query,
        'legal_search_error': legal_search_error,
        'legal_search_error_fields': legal_search_error_fields,
        'social_image_identifier': 'legal',
    }, status=400 if legal_search_error else 200)


def get_legal_category_order(results, result_type):
    """ Return categories in pre-defined order, moving categories with empty
        results to the end.
    """
    categories = ['admin_fines', 'advisory_opinions', 'adrs', 'murs', 'regulations', 'rulemakings', 'statutes']
    category_order = [x for x in categories if results.get('total_' + x, 0) > 0] + \
        [x for x in categories if results.get('total_' + x, 0) == 0]

    # Default to 'admin_fines' first if result_type is 'all', because we dont want 'all' in category_order
    result_type = 'admin_fines' if result_type == 'all' else result_type

    return category_order


def legal_document_redirect(request):
    """
    Redirects to the appropriate legal document on the main website based on filename.
    This endpoint is designed to work with proxy redirects from legacy domains.

    Query parameter:
    - filename: The document filename to search for (without .pdf extension)

    Examples:
    - /legal/search/documents/?filename=1069112
    - /legal/search/documents/?filename=00000182
    - /legal/search/documents/?filename=12190292128
    """
    filename = request.GET.get('filename', '').strip()
    if not filename:
        raise Http404("Filename parameter is required")

    try:
        document_url = api_caller.find_legal_document_by_filename(filename)
        if document_url:
            return HttpResponseRedirect(document_url)
        else:
            raise Http404(f"Document with filename '{filename}' not found")
    except Exception as e:
        logger.error(f"Error searching for filename {filename}: {e}")
        raise Http404("Unable to retrieve document information")


def rulemaking_document_redirect(request):
    """
    Redirects to the appropriate rulemaking document on the main website based on doc_id.
    This endpoint is designed to work with proxy redirects from legacy domains.

    Query parameter:
    - doc_id: The rulemaking document ID

    Example:
    - /legal/search/rulemakings/documents/?doc_id=420899
    """
    doc_id = request.GET.get('doc_id', '').strip()
    if not doc_id:
        raise Http404("doc_id parameter is required")

    try:
        doc_id = int(doc_id)
    except ValueError:
        raise Http404("doc_id parameter must be an integer")

    try:
        document_url = api_caller.find_rulemaking_document_by_doc_id(doc_id)
        if document_url:
            return HttpResponseRedirect(document_url)
        else:
            raise Http404(f"Rulemaking document with doc_id '{doc_id}' not found")
    except Exception as e:
        logger.error(f"Error searching for rulemaking doc_id {doc_id}: {e}")
        raise Http404("Unable to retrieve rulemaking document information")

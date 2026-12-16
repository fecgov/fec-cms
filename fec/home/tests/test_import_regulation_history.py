import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from home.management.commands import import_regulation_history as importer


parse_citation_index = importer.parse_citation_index
parse_conversion_table = importer.parse_conversion_table


class TestImportRegulationHistory(unittest.TestCase):
    @mock.patch.object(importer, 'CONVERSION_TABLE_URLS', ['/conversions/'])
    @mock.patch.object(importer, 'CITATION_INDEX_URLS', ['/citations/'])
    @mock.patch.object(importer.requests, 'Session')
    def test_command_dry_run_and_write_build_merged_index(self, session_class):
        citation_response = mock.Mock(text='''<table>
            <tr><td>114.5</td><td>-</td><td>Later record</td><td>1980</td></tr>
            <tr><td>-</td><td>-</td><td>Earlier record</td><td>1977</td></tr>
        </table>''')
        conversion_response = mock.Mock(text='''<table>
            <tr><td>114.5</td><td>-</td><td>114.4</td></tr>
            <tr><td>200.1</td><td>-</td><td>200.2</td></tr>
        </table>''')
        session = session_class.return_value
        session.get.side_effect = [
            citation_response, conversion_response,
            citation_response, conversion_response,
        ]

        with tempfile.TemporaryDirectory() as directory:
            output_path = Path(directory) / 'history.json'
            command = importer.Command()
            command.handle(dry_run=True, output=str(output_path), timeout=7)
            self.assertFalse(output_path.exists())

            command.handle(dry_run=False, output=str(output_path), timeout=7)
            history = json.loads(output_path.read_text())

        self.assertEqual(
            [event['year'] for event in history['114.5']['events']],
            [1977, 1980],
        )
        self.assertEqual(
            history['114.5']['conversions'][0]['related_section'],
            '114.4',
        )
        self.assertEqual(history['200.1']['events'], [])
        self.assertEqual(
            history['200.1']['conversions'][0]['related_section'],
            '200.2',
        )
        self.assertEqual(session.get.call_count, 4)
        session.get.assert_any_call(
            'https://www.fec.gov/citations/',
            timeout=7,
        )
        citation_response.raise_for_status.assert_called()
        conversion_response.raise_for_status.assert_called()

    def test_same_pdf_does_not_collapse_distinct_subjects(self):
        events = parse_citation_index('''<table>
            <tr><td>102.7</td><td>(a)</td><td>Treasurer</td>
                <td><a href="/notice.pdf">1980</a></td></tr>
            <tr><td>102.7</td><td>(a)</td><td>Records</td>
                <td><a href="/notice.pdf">1980</a></td></tr>
            </table>''', 'https://www.fec.gov/index/')
        self.assertEqual([event['subject'] for event in events], ['Treasurer', 'Records'])

    def test_merge_preserves_same_year_table_order_instead_of_sorting_urls(self):
        events = parse_citation_index('''<table>
            <tr><td>110.14</td><td>(g)(2)</td><td>Deleted</td>
                <td><a href="/z.pdf">2014</a></td></tr>
            <tr><td>-</td><td>-</td><td>Reporting by delegate committee</td>
                <td><a href="/z.pdf">2014</a></td></tr>
            <tr><td>-</td><td>-</td><td>-</td>
                <td><a href="/a.pdf">2014</a></td></tr>
            </table>''', 'https://www.fec.gov/index/')
        for event in events:
            event.pop('section')

        history = importer.merge_history({'110.14': events})

        self.assertEqual(
            [(event['subject'], event['source_url']) for event in history['110.14']['events']],
            [
                ('Deleted', 'https://www.fec.gov/z.pdf'),
                ('Reporting by delegate committee', 'https://www.fec.gov/z.pdf'),
                ('Reporting by delegate committee', 'https://www.fec.gov/a.pdf'),
            ],
        )

    def test_no_ej_annotation_preserves_subsection_case(self):
        conversions = parse_conversion_table('''<table>
            <tr><td>100.82</td><td>(e)(2)(i)</td>
                <td>100.7(b)(11)(i)(B)(1), No E&amp;J</td></tr>
            </table>''', 'https://www.fec.gov/conversions/')
        self.assertEqual(conversions['100.82'][0]['related_section'], '100.7(b)(11)(i)(B)(1)')

    def test_parse_citation_index_keeps_section_and_year_rows(self):
        events = parse_citation_index(
            """
            <table>
              <tr><th>Citation</th><th>Subsection</th><th>Subject</th><th>Year</th></tr>
              <tr><td>114.5</td><td>-</td><td>Separate segregated funds</td>
                  <td><a href="/legal-resources/e-and-j/">1977</a></td></tr>
              <tr><td>-</td><td>-</td><td>-</td><td>1980</td></tr>
            </table>
            """,
            'https://www.fec.gov/legal-resources/index/',
        )

        self.assertEqual([event['section'] for event in events], ['114.5', '114.5'])
        self.assertEqual([event['year'] for event in events], [1977, 1980])
        self.assertEqual(events[0]['subject'], 'Separate segregated funds')
        self.assertEqual(events[0]['subsection'], '')
        self.assertEqual(events[0]['source_url'], 'https://www.fec.gov/legal-resources/e-and-j/')
        self.assertEqual(events[1]['source_url'], 'https://www.fec.gov/legal-resources/index/')

    def test_parse_citation_index_keeps_subsection_rows(self):
        events = parse_citation_index(
            """
            <table>
              <tr><th>Citation</th><th>Subsection</th><th>Subject</th><th>Year</th></tr>
              <tr><td>102.7</td><td>-</td><td>Organization of political committees</td>
                  <td>1977</td></tr>
              <tr><td>-</td><td>(a)</td><td>Treasurer requirement</td><td>1980</td></tr>
              <tr><td>-</td><td>-</td><td>-</td><td>2002</td></tr>
            </table>
            """,
            'https://www.fec.gov/legal-resources/index/',
        )

        self.assertEqual(
            [(event['year'], event['subsection']) for event in events],
            [(1977, ''), (1980, '(a)'), (2002, '(a)')],
        )

    def test_parse_citation_index_does_not_inherit_asterisk(self):
        events = parse_citation_index(
            """
            <table>
              <tr><th>Citation</th><th>Subsection</th><th>Subject</th><th>Year</th></tr>
              <tr><td>107.2</td><td>-</td><td>* Reports by host committees</td>
                  <td>1994</td></tr>
              <tr><td>-</td><td>-</td><td>-</td><td>2003</td></tr>
            </table>
            """,
            'https://www.fec.gov/legal-resources/index/',
        )

        self.assertEqual(
            [event['subject'] for event in events],
            ['* Reports by host committees', 'Reports by host committees'],
        )

    def test_parse_conversion_table_creates_redesignation_records(self):
        conversions = parse_conversion_table(
            """
            <table>
              <tr><th>Current Regulation</th><th></th><th>Previously Cited at:</th></tr>
              <tr><td>100.2</td><td>-</td><td>100.6</td></tr>
              <tr><td>100.3</td><td>(a)(3)</td><td>100.2</td></tr>
            </table>
            """,
            'https://www.fec.gov/legal-resources/conversions/',
        )

        self.assertEqual(conversions['100.2'][0]['action'], 'Redesignated')
        self.assertEqual(conversions['100.2'][0]['current_subsection'], '')
        self.assertEqual(conversions['100.2'][0]['related_section'], '100.6')
        self.assertEqual(conversions['100.3'][0]['description'], 'Previously cited at § 100.2')

    def test_parse_conversion_table_formats_multiple_previous_citations(self):
        conversions = parse_conversion_table(
            """
            <table>
              <tr><th>Current Regulation</th><th></th><th>Previously Cited at:</th></tr>
              <tr><td>2.2</td><td>-</td><td>2.3; 2.4; 2.5</td></tr>
            </table>
            """,
            'https://www.fec.gov/legal-resources/conversions/',
        )

        self.assertEqual(
            conversions['2.2'][0]['description'],
            'Previously cited at § 2.3, § 2.4 and § 2.5',
        )

    def test_parse_conversion_table_preserves_unavailable_previous_ej(self):
        conversions = parse_conversion_table(
            """
            <table>
              <tr><th>Current Regulation</th><th></th><th>Previously Cited at:</th></tr>
              <tr><td>2.5</td><td>(a)</td><td>3.2(b)(2); no E&amp;J available</td></tr>
              <tr><td>2.4</td><td>-</td><td>3.2</td></tr>
            </table>
            """,
            'https://www.fec.gov/legal-resources/conversions/',
        )

        self.assertEqual(conversions['2.5'][0]['related_section'], '3.2(b)(2)')
        self.assertTrue(conversions['2.5'][0]['previous_ej_unavailable'])
        self.assertNotIn('previous_ej_unavailable', conversions['2.4'][0])

    def test_parse_conversion_table_corrects_dropped_zero_sequences(self):
        conversions = parse_conversion_table(
            """
            <table>
              <tr><th>Current Regulation</th><th></th><th>Previously Cited at:</th></tr>
              <tr><td>100.79</td><td>-</td><td>100.7(b)(8)</td></tr>
              <tr><td>100.8</td><td>-</td><td>100.7(b)(9)</td></tr>
              <tr><td>100.81</td><td>-</td><td>100.7(b)(10)</td></tr>
              <tr><td>100.89</td><td>-</td><td>100.7(b)(17)</td></tr>
              <tr><td>100.9</td><td>-</td><td>100.7(b)(18)</td></tr>
              <tr><td>100.91</td><td>-</td><td>100.7(b)(20)</td></tr>
              <tr><td>100.139</td><td>-</td><td>100.8(b)(9)</td></tr>
              <tr><td>100.14</td><td>-</td><td>100.8(b)(10)</td></tr>
              <tr><td>100.141</td><td>-</td><td>100.8(b)(11)</td></tr>
              <tr><td>100.149</td><td>-</td><td>100.8(b)(18)</td></tr>
              <tr><td>100.15</td><td>-</td><td>100.8(b)(19)</td></tr>
              <tr><td>100.151</td><td>-</td><td>100.8(b)(20)</td></tr>
            </table>
            """,
            'https://www.fec.gov/legal-resources/conversion-tables-appendix-part-100/',
        )

        self.assertNotIn(
            '100.7(b)(9)',
            [item['related_section'] for item in conversions.get('100.8', [])],
        )
        self.assertEqual(
            conversions['100.80'][0]['related_section'],
            '100.7(b)(9)',
        )
        self.assertEqual(
            conversions['100.90'][0]['related_section'],
            '100.7(b)(18)',
        )
        self.assertEqual(
            conversions['100.140'][0]['related_section'],
            '100.8(b)(10)',
        )
        self.assertEqual(
            conversions['100.150'][0]['related_section'],
            '100.8(b)(19)',
        )

    def test_parse_conversion_table_preserves_valid_short_citations(self):
        conversions = parse_conversion_table(
            """
            <table>
              <tr><th>Current Regulation</th><th></th><th>Previously Cited at:</th></tr>
              <tr><td>100.13</td><td>-</td><td>100.1</td></tr>
              <tr><td>100.14</td><td>-</td><td>100.2</td></tr>
              <tr><td>100.15</td><td>-</td><td>100.3</td></tr>
            </table>
            """,
            'https://www.fec.gov/legal-resources/conversions/',
        )

        self.assertIn('100.14', conversions)
        self.assertNotIn('100.140', conversions)

    def test_parse_conversion_table_ignores_non_regulation_columns(self):
        conversions = parse_conversion_table(
            """
            <table>
              <tr><th>1980 U.S. Code Cites 2 U.S.C Section</th>
                  <th>1980 Regulations</th><th>Topic</th></tr>
              <tr><td>431(1)</td><td>100.2</td><td>Election</td></tr>
            </table>
            """,
            'https://www.fec.gov/legal-resources/conversion-index/',
        )

        self.assertEqual(conversions, {})

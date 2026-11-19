import unittest
from patent_collector.pdf_text import extract_description_pages

class PdfTextTests(unittest.TestCase):
 def test_specification_only_with_real_page_numbers(self):
  pages=['Header\n명세서\n도면의 간단한 설명\n'+('그림 설명 '*20),'발명의 상세한 설명\n'+('상세한 발명 내용 '*100),'마지막 설명\n'+('발명 내용 '*30)+'\n(57) 청구의 범위\n청구항 1\nNOT DESCRIPTION']
  paragraphs=extract_description_pages(pages)
  self.assertEqual([p['source_page'] for p in paragraphs],[1,2,3]);self.assertNotIn('NOT DESCRIPTION',''.join(p['text'] for p in paragraphs));self.assertIsNone(paragraphs[0]['original_num'])
 def test_abridged_publication_is_not_fulltext(self):
  with self.assertRaisesRegex(ValueError,'omitted'):extract_description_pages(['명세서\n발명의 상세한 설명\n본 내용은 요부공개 건이므로 전문내용을 수록하지 않았음\n'+('청구항 '*200)])
 def test_scanned_or_no_detail_heading_is_not_complete(self):
  with self.assertRaises(ValueError):extract_description_pages(['명세서\n그림 설명\n'+('청구항 '*200)])

class PdfHeaderTests(unittest.TestCase):
 def test_kind_code_digits_are_not_part_of_registration_number(self):
  from patent_collector.pdf_text import validate_pdf_header
  validate_pdf_header(['(11) 등록번호 10-0226787\n(12) 등록특허공보(B1)'],'KR100226787B1')
  with self.assertRaises(ValueError):validate_pdf_header(['(11) 등록번호 10-0226788'],'KR100226787B1')

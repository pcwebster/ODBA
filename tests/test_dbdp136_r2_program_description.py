"""DBDP-136: direct PE mission text, not nested project narrative."""

from pathlib import Path
import sys
import unittest
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import etl_budget as etl


_PROGRAM_XML = f"""<JustificationBook xmlns="{etl.JB_NS}" xmlns:r2="urn:odba:r2-test">
  <BudgetYear>2027</BudgetYear>
  <r2:ProgramElementList>
    <r2:ProgramElement>
      <r2:ProgramElementNumber>0600001D</r2:ProgramElementNumber>
      <r2:BudgetActivityNumber>01</r2:BudgetActivityNumber>
      <r2:ProgramElementMissionDescription>
        First paragraph.

Second paragraph with  internal spaces.
      </r2:ProgramElementMissionDescription>
      <r2:ProjectList><r2:Project><r2:R2aExhibit>
        <r2:ProjectMissionDescription>Not a PE description.</r2:ProjectMissionDescription>
      </r2:R2aExhibit></r2:Project></r2:ProjectList>
    </r2:ProgramElement>
    <r2:ProgramElement>
      <r2:ProgramElementNumber>0600002D</r2:ProgramElementNumber>
      <r2:BudgetActivityNumber>01</r2:BudgetActivityNumber>
      <r2:Description>Not the PE mission field.</r2:Description>
      <r2:ProjectList><r2:Project><r2:R2aExhibit>
        <r2:ProjectMissionDescription>Do not use this fallback.</r2:ProjectMissionDescription>
      </r2:R2aExhibit></r2:Project></r2:ProjectList>
    </r2:ProgramElement>
  </r2:ProgramElementList>
</JustificationBook>"""


class R2ProgramDescriptionTests(unittest.TestCase):
    def test_direct_program_text_preserves_program_grain(self):
        with TemporaryDirectory() as tmp:
            source = Path(tmp) / "RDTE_SYNTH_PB_2027.xml"
            source.write_text(_PROGRAM_XML, encoding="utf-8")
            rows = etl.parse_rdte_xml(source)

        self.assertEqual(len(rows), 2)
        self.assertEqual(
            rows[0]["description"],
            "First paragraph.\n\nSecond paragraph with  internal spaces.",
        )
        self.assertEqual(rows[1]["description"], "")
        self.assertEqual([row["record_id"] for row in rows], [
            etl.make_content_id(source.name, "0600001D", "01"),
            etl.make_content_id(source.name, "0600002D", "01"),
        ])


if __name__ == "__main__":
    unittest.main()

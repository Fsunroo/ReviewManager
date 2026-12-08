"""Export a snapshot of the screening decisions and PRISMA counts."""
import io
import json

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

from import_exports import CRITERIA


def workbook(snapshot):
    book = Workbook()
    summary = book.active
    summary.title = "Summary"
    flow = snapshot["reviewFlow"]
    summary.append(("Measure", "Count"))
    for row in (
        ("Identified records", snapshot["identified"]),
        ("Duplicate occurrences removed", snapshot["duplicatesRemoved"]),
        ("Unique records", snapshot["deduplicated"]),
        ("Pending title and abstract screening", flow["primaryPending"]),
        ("Records screened", flow["primaryScreened"]),
        ("Records excluded at title and abstract screening", flow["primaryExcluded"]),
        ("Reports sought for retrieval", flow["secondaryTotal"]),
        ("Reports not retrieved", flow["notRetrieved"]),
        ("Reports assessed with full text", flow["assessed"]),
        ("Full-text decisions pending", flow["secondaryPending"]),
        ("Reports excluded at full text", flow["secondaryExcluded"]),
        ("Included reports", flow["includedReports"]),
        ("Included studies", flow["includedStudies"]),
        *snapshot["sources"].items(),
    ):
        summary.append(row)

    articles = book.create_sheet("Articles")
    columns = ("Joint ID", "Title", "Authors", "Year", "Journal / venue", "DOI", "PMID",
               "Publication type", "Preferred record URL", "Retrieved from", "Record occurrences",
               "Eligibility decision", "Primary reason code", "Decision rationale", *snapshot.get("project", {}).get("criteria", CRITERIA),
               "Evidence URL", "Screened date")
    workflow = {"Screening stage": "screeningStage", "Retrieval status": "retrievalStatus",
                "Secondary review status": "secondaryReviewStatus", "Study ID": "studyId",
                "Notes": "notes"}
    articles.append((*columns, *workflow, "Abstracts"))
    for article in snapshot["articles"]:
        abstracts = "\n\n".join(f"{a['source']}: {a['text']}" for a in article["abstracts"])
        append_literals(articles, [article["data"].get(key) for key in columns]
                        + [article.get(key) for key in workflow.values()] + [abstracts])

    history = book.create_sheet("Review history")
    history.append(("Article", "Timestamp (Tehran)", "Reviewer", "Previous decision", "Saved decision", "Rationale"))
    for change in snapshot["history"]:
        before = json.loads(change["previous"])["data"]
        after = json.loads(change["current"])["data"]
        append_literals(history, (change["article_id"], change["timestamp"], change.get("actor_email"), before["Eligibility decision"],
                        after["Eligibility decision"], after.get("Decision rationale")))

    for sheet in book:
        sheet.freeze_panes = "B2"
        sheet.auto_filter.ref = sheet.dimensions
        for cell in sheet[1]:
            cell.font = Font(color="FFFFFF", bold=True)
            cell.fill = PatternFill(patternType="solid", fgColor="142C48")
        for column in range(1, sheet.max_column + 1):
            sheet.column_dimensions[get_column_letter(column)].width = 28
    summary.column_dimensions["A"].width = 52
    articles.column_dimensions["B"].width = 70
    articles.column_dimensions["C"].width = 45
    output = io.BytesIO()
    book.save(output)
    return output.getvalue()


def append_literals(sheet, values):
    sheet.append([ILLEGAL_CHARACTERS_RE.sub("", value) if isinstance(value, str) else value
                  for value in values])
    for cell in sheet[sheet.max_row]:
        if cell.data_type in ("f", "e"):
            cell.data_type = "s"

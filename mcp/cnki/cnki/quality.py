"""Keep search controls and observed result order as independent evidence."""

import re


def observed_order(papers, sort_by):
    if sort_by == "relevance":
        return {"status": "not_measurable", "known": 0, "unknown": 0, "inversions": 0}
    values = []
    for paper in papers:
        value = paper.get("citations")
        if sort_by == "time":
            date = str(paper.get("publication_date") or "")
            value = re.match(r"((?:19|20)\d{2})[-/](\d{1,2})[-/](\d{1,2})", date)
            year = str(paper.get("year") or "")
            value = tuple(map(int, value.groups())) if value else (
                (int(year), 0, 0) if year.isdigit() else None
            )
        if value is not None:
            values.append(value)
    if sort_by == "time" and any(not value[1] for value in values):
        # Mixing year-only and exact dates cannot establish month/day order.
        values = [value[0] for value in values]
    inversions = sum(left < right for left, right in zip(values, values[1:]))
    status = "contradicted" if inversions else (
        "consistent_in_sample" if len(set(values)) >= 2 else "insufficient_evidence"
    )
    return {
        "status": status, "known": len(values), "unknown": len(papers) - len(values),
        "inversions": inversions,
    }

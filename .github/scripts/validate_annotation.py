"""Check curation_tables/annotation.tsv before it is exported to CAS.

Table checks:
- every row has as many fields as the header;
- cell_set_accession is present and unique;
- labelset is one of the names in labelset.tsv;
- every parent_cell_set_accession exists, and parent_cell_set_name matches
  that parent's cell_label.

Cell Ontology checks, against the SemSQL cl.db of the latest CL release:
- cell_ontology_term_id is a CL CURIE (CL:nnnnnnn) and cell_ontology_term is
  filled in whenever the ID is;
- the term exists and is a cell type (a subclass of CL:0000000);
- the term is not obsolete (the replacement is named, where CL gives one);
- cell_ontology_term matches the CL label.
A term missing from the release is looked up on CL master. If it is there,
the term was minted since the last release: that is reported as a warning,
and its label is checked against master instead.

A CL label with no ID is a warning. With --baseline (the curation_tables of
the branch a pull request merges into), it is an error when the pull request
introduces it, so existing cases don't block unrelated changes.

Prints every problem found and exits 1 if there is any error. Under GitHub
Actions, problems are also emitted as annotations on annotation.tsv and
listed in the job summary.

Usage: validate_annotation.py <curation_tables dir> <cl.db> [--baseline <dir>]
"""
import argparse
import os
import re
import sqlite3
import sys
import urllib.request
from pathlib import Path

CL_EDIT_URL = (
    "https://raw.githubusercontent.com/obophenotype/cell-ontology/master/"
    "src/ontology/cl-edit.owl"
)
CL_CURIE = re.compile(r"^CL:\d{7}$")


class Problems:
    def __init__(self):
        self.items = []  # (level, file, line, accession, message)

    def add(self, level, file, line, accession, message):
        self.items.append((level, file, line, accession, message))

    def error(self, *args):
        self.add("error", *args)

    def warning(self, *args):
        self.add("warning", *args)

    def count(self, level):
        return sum(1 for item in self.items if item[0] == level)


def read_tsv(path, problems):
    with open(path, newline="") as f:
        lines = f.read().splitlines()
    header = lines[0].split("\t")
    rows = []
    for n, line in enumerate(lines[1:], start=2):
        if not line.strip():
            continue
        fields = line.split("\t")
        if len(fields) != len(header):
            problems.error(
                path.name, n, "", f"{len(fields)} fields, expected {len(header)}"
            )
            continue
        rows.append((n, dict(zip(header, fields))))
    return rows


def check_table(rows, labelsets, problems):
    by_acc = {}
    for n, r in rows:
        acc = r["cell_set_accession"]
        if not acc:
            problems.error("annotation.tsv", n, "", "empty cell_set_accession")
        elif acc in by_acc:
            problems.error("annotation.tsv", n, acc, f"duplicate cell_set_accession {acc}")
        else:
            by_acc[acc] = r
        if r["labelset"] not in labelsets:
            problems.error(
                "annotation.tsv", n, acc,
                f"labelset '{r['labelset']}' is not in labelset.tsv",
            )
    for n, r in rows:
        parent = r["parent_cell_set_accession"]
        acc = r["cell_set_accession"]
        if not parent:
            continue
        if parent not in by_acc:
            problems.error("annotation.tsv", n, acc, f"parent {parent} is not in the table")
        elif r["parent_cell_set_name"] != by_acc[parent]["cell_label"]:
            problems.error(
                "annotation.tsv", n, acc,
                f"parent_cell_set_name '{r['parent_cell_set_name']}' should be "
                f"'{by_acc[parent]['cell_label']}'",
            )


def cl_release_terms(cl_db, curies):
    """Return {curie: (label, is_cell, obsolete, replaced_by)} for curies in cl.db."""
    con = sqlite3.connect(cl_db)
    found = {}
    for curie in curies:
        label = con.execute(
            "SELECT value FROM statements WHERE subject = ? AND predicate = 'rdfs:label'",
            (curie,),
        ).fetchone()
        if label is None:
            continue
        is_cell = con.execute(
            "SELECT 1 FROM entailed_edge WHERE subject = ? "
            "AND predicate = 'rdfs:subClassOf' AND object = 'CL:0000000'",
            (curie,),
        ).fetchone() is not None
        obsolete = con.execute(
            "SELECT 1 FROM statements WHERE subject = ? "
            "AND predicate = 'owl:deprecated' AND value = 'true'",
            (curie,),
        ).fetchone() is not None
        replaced = con.execute(
            "SELECT object FROM statements WHERE subject = ? AND predicate = 'IAO:0100001'",
            (curie,),
        ).fetchone()
        found[curie] = (label[0], is_cell, obsolete, replaced[0] if replaced else None)
    con.close()
    return found


def cl_master_labels(curies):
    """Return {curie: label} for curies declared on CL master."""
    with urllib.request.urlopen(CL_EDIT_URL, timeout=120) as resp:
        text = resp.read().decode("utf-8")
    labels = {}
    for curie in curies:
        iri = "obo:" + curie.replace(":", "_")
        if f"Declaration(Class({iri}))" not in text:
            continue
        m = re.search(
            r"AnnotationAssertion\((?:Annotation\([^)]*\) )*rdfs:label "
            + re.escape(iri)
            + r' "((?:[^"\\]|\\.)*)"',
            text,
        )
        labels[curie] = m.group(1) if m else ""
    return labels


def labels_without_id(rows):
    """Return {(accession, label)} for rows with a CL label but no CL ID."""
    return {
        (r["cell_set_accession"], r["cell_ontology_term"].strip())
        for _, r in rows
        if r["cell_ontology_term"].strip() and not r["cell_ontology_term_id"].strip()
    }


def check_cl_terms(rows, cl_db, problems, baseline=None):
    used = {}
    for n, r in rows:
        curie = r["cell_ontology_term_id"].strip()
        label = r["cell_ontology_term"].strip()
        acc = r["cell_set_accession"]
        if not curie:
            # A label with no ID is often a placeholder for a pending mapping
            # or new term request: an error only where a pull request adds it.
            if label:
                level = "error" if baseline is not None and (acc, label) not in baseline else "warning"
                note = " (introduced by this pull request)" if level == "error" else ""
                problems.add(
                    level, "annotation.tsv", n, acc,
                    f"cell_ontology_term '{label}' has no cell_ontology_term_id{note}",
                )
            continue
        if not CL_CURIE.match(curie):
            problems.error(
                "annotation.tsv", n, acc,
                f"cell_ontology_term_id '{curie}' is not a CL CURIE (CL:nnnnnnn)",
            )
            continue
        if not label:
            problems.error("annotation.tsv", n, acc, f"{curie} has no cell_ontology_term")
        used.setdefault(curie, []).append((n, acc, label))

    release = cl_release_terms(cl_db, used)
    unreleased = sorted(set(used) - set(release))
    master = cl_master_labels(unreleased) if unreleased else {}

    for curie, uses in used.items():
        if curie in release:
            cl_label, is_cell, obsolete, replaced_by = release[curie]
            if obsolete:
                hint = f"; replaced by {replaced_by}" if replaced_by else ""
                for n, acc, _ in uses:
                    problems.error("annotation.tsv", n, acc, f"{curie} is obsolete in CL{hint}")
                continue
            if not is_cell:
                for n, acc, _ in uses:
                    problems.error(
                        "annotation.tsv", n, acc,
                        f"{curie} '{cl_label}' is not a cell type (CL:0000000)",
                    )
        elif curie in master:
            cl_label = master[curie]
            for n, acc, _ in uses:
                problems.warning(
                    "annotation.tsv", n, acc,
                    f"{curie} is on CL master but not yet in a CL release",
                )
        else:
            for n, acc, _ in uses:
                problems.error(
                    "annotation.tsv", n, acc, f"{curie} is not in CL (release or master)"
                )
            continue
        for n, acc, label in uses:
            if label and label != cl_label:
                problems.error(
                    "annotation.tsv", n, acc,
                    f"cell_ontology_term '{label}' does not match the CL label "
                    f"of {curie}: '{cl_label}'",
                )


def report(problems, tables_dir, n_rows):
    order = sorted(problems.items, key=lambda p: (p[0] != "error", p[1], p[2]))
    for level, file, line, acc, message in order:
        where = f"{file} line {line}" + (f" ({acc})" if acc else "")
        print(f"{level.upper()}: {where}: {message}")
    summary = (
        f"{n_rows} rows checked: {problems.count('error')} error(s), "
        f"{problems.count('warning')} warning(s)."
    )
    print(summary)

    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    for level, file, line, acc, message in order:
        text = (f"{acc}: " if acc else "") + message
        text = text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        print(f"::{level} file={tables_dir}/{file},line={line}::{text}")
    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        with open(step_summary, "a") as f:
            f.write(f"## Curation table checks\n\n{summary}\n\n")
            if order:
                f.write("| Level | Line | Cell set | Problem |\n|---|---|---|---|\n")
                for level, file, line, acc, message in order:
                    cell = message.replace("|", "\\|")
                    f.write(f"| {level} | {file}:{line} | {acc} | {cell} |\n")
                f.write("\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("tables_dir")
    parser.add_argument("cl_db")
    parser.add_argument(
        "--baseline",
        help="curation_tables of the base branch; a CL label with no ID is an "
        "error only if it is not there",
    )
    args = parser.parse_args()

    tables = Path(args.tables_dir)
    problems = Problems()
    rows = read_tsv(tables / "annotation.tsv", problems)
    labelsets = {r["name"] for _, r in read_tsv(tables / "labelset.tsv", problems)}
    check_table(rows, labelsets, problems)
    baseline = None
    if args.baseline:
        baseline = labels_without_id(read_tsv(Path(args.baseline) / "annotation.tsv", Problems()))
    check_cl_terms(rows, args.cl_db, problems, baseline)

    report(problems, args.tables_dir.rstrip("/"), len(rows))
    return 1 if problems.count("error") else 0


if __name__ == "__main__":
    sys.exit(main())

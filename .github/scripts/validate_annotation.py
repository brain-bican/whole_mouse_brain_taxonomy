"""Check curation_tables/annotation.tsv before it is exported to CAS.

Table checks:
- every row has as many fields as the header;
- cell_set_accession is present and unique;
- labelset is one of the names in labelset.tsv;
- every parent_cell_set_accession exists, and parent_cell_set_name matches
  that parent's cell_label.

Cell Ontology checks, against the SemSQL cl.db of the latest CL release:
- cell_ontology_term_id is a CL CURIE (CL:nnnnnnn) and cell_ontology_term is
  filled in whenever the ID is (a label with no ID is only a warning);
- the term exists and is a cell type (a subclass of CL:0000000);
- the term is not obsolete (the replacement is named, where CL gives one);
- cell_ontology_term matches the CL label.
A term missing from the release is looked up on CL master. If it is there,
the term was minted since the last release: that is reported as a warning,
and its label is checked against master instead.

Prints every problem found and exits 1 if there is any error.

Usage: validate_annotation.py <curation_tables dir> <cl.db>
"""
import csv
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


def read_tsv(path):
    with open(path, newline="") as f:
        lines = f.read().splitlines()
    header = lines[0].split("\t")
    rows = []
    errors = []
    for n, line in enumerate(lines[1:], start=2):
        if not line.strip():
            continue
        fields = line.split("\t")
        if len(fields) != len(header):
            errors.append(
                f"{path.name} line {n}: {len(fields)} fields, expected {len(header)}"
            )
            continue
        rows.append((n, dict(zip(header, fields))))
    return rows, errors


def check_table(rows, labelsets):
    errors = []
    by_acc = {}
    for n, r in rows:
        acc = r["cell_set_accession"]
        if not acc:
            errors.append(f"line {n}: empty cell_set_accession")
        elif acc in by_acc:
            errors.append(f"line {n}: duplicate cell_set_accession {acc}")
        else:
            by_acc[acc] = r
        if r["labelset"] not in labelsets:
            errors.append(
                f"line {n} ({acc}): labelset '{r['labelset']}' is not in labelset.tsv"
            )
    for n, r in rows:
        parent = r["parent_cell_set_accession"]
        if not parent:
            continue
        if parent not in by_acc:
            errors.append(
                f"line {n} ({r['cell_set_accession']}): parent {parent} is not in the table"
            )
        elif r["parent_cell_set_name"] != by_acc[parent]["cell_label"]:
            errors.append(
                f"line {n} ({r['cell_set_accession']}): parent_cell_set_name "
                f"'{r['parent_cell_set_name']}' should be '{by_acc[parent]['cell_label']}'"
            )
    return errors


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


def check_cl_terms(rows, cl_db):
    errors, warnings = [], []
    used = {}
    for n, r in rows:
        curie = r["cell_ontology_term_id"].strip()
        label = r["cell_ontology_term"].strip()
        where = f"line {n} ({r['cell_set_accession']})"
        if not curie:
            # A label with no ID is often a placeholder for a pending mapping or new term request.
            if label:
                warnings.append(f"{where}: cell_ontology_term '{label}' has no cell_ontology_term_id")
            continue
        if not CL_CURIE.match(curie):
            errors.append(f"{where}: cell_ontology_term_id '{curie}' is not a CL CURIE (CL:nnnnnnn)")
            continue
        if not label:
            errors.append(f"{where}: {curie} has no cell_ontology_term")
        used.setdefault(curie, []).append((where, label))

    release = cl_release_terms(cl_db, used)
    unreleased = sorted(set(used) - set(release))
    master = cl_master_labels(unreleased) if unreleased else {}

    for curie, uses in used.items():
        if curie in release:
            cl_label, is_cell, obsolete, replaced_by = release[curie]
            if obsolete:
                hint = f"; replaced by {replaced_by}" if replaced_by else ""
                for where, _ in uses:
                    errors.append(f"{where}: {curie} is obsolete in CL{hint}")
                continue
            if not is_cell:
                for where, _ in uses:
                    errors.append(f"{where}: {curie} '{cl_label}' is not a cell type (CL:0000000)")
        elif curie in master:
            cl_label = master[curie]
            for where, _ in uses:
                warnings.append(f"{where}: {curie} is on CL master but not yet in a CL release")
        else:
            for where, _ in uses:
                errors.append(f"{where}: {curie} is not in CL (release or master)")
            continue
        for where, label in uses:
            if label and label != cl_label:
                errors.append(
                    f"{where}: cell_ontology_term '{label}' does not match the CL label "
                    f"of {curie}: '{cl_label}'"
                )
    return errors, warnings


def main(tables_dir, cl_db):
    tables = Path(tables_dir)
    rows, errors = read_tsv(tables / "annotation.tsv")
    labelset_rows, labelset_errors = read_tsv(tables / "labelset.tsv")
    errors += labelset_errors
    labelsets = {r["name"] for _, r in labelset_rows}
    errors += check_table(rows, labelsets)
    cl_errors, warnings = check_cl_terms(rows, cl_db)
    errors += cl_errors

    for w in warnings:
        print(f"WARNING: {w}")
    for e in errors:
        print(f"ERROR: {e}")
    print(f"{len(rows)} rows checked: {len(errors)} error(s), {len(warnings)} warning(s).")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))

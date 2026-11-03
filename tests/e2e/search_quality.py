"""Search quality on the running stack: keyword vs vector vs hybrid (`make search-eval`).

Uploads a small fixed corpus (English + German) into a fresh tenant, then asks queries
whose answer is known. Most are paraphrases that share few or no words with their
document, some cross the language. Reports per mode how often the right document is
first (hit@1), in the top 3 (hit@3), and the mean reciprocal rank (MRR).

Not a test: there's no pass mark. Run it before and after changing the model, the
chunking or the fusion, and compare.
"""
from __future__ import annotations

import sys
import time

import test_stack as e2e

DOCS = {
    "vacation.txt": "Employees accrue 25 days of paid annual leave per calendar year. Unused leave can be "
                    "carried over until the end of March of the following year. Requests must be approved by "
                    "your line manager at least two weeks in advance through the HR portal.",
    "expenses.txt": "Business travel costs are reimbursed within 30 days of submitting receipts. Economy class "
                    "is required for flights under six hours. Hotel stays are capped at 180 euros per night; "
                    "meals are covered by a daily allowance instead of individual receipts.",
    "password.txt": "To reset a forgotten login, open the sign-in page and choose the recovery link. A one-time "
                    "code is sent to your registered phone. New credentials must be at least 14 characters and "
                    "cannot reuse any of the last five.",
    "incident.txt": "When the production database becomes unreachable, the on-call engineer declares an incident "
                    "in the status channel, fails over to the replica, and posts an update to customers every "
                    "thirty minutes until service is restored. A post-mortem follows within five working days.",
    "onboarding.txt": "In their first week new hires receive a laptop, meet their buddy, and complete the security "
                      "awareness course. By the end of the first month they should have shipped a small change "
                      "to production with a reviewer from their team.",
    "garden.txt": "Tomatoes need at least six hours of direct sun and deep watering twice a week. Pinch off the "
                  "side shoots so the plant puts its energy into fruit, and tie the main stem to a stake as it "
                  "grows taller.",
    "bread.txt": "For a sourdough loaf, feed the starter the night before, mix flour, water and salt, then let "
                 "the dough rise slowly in the fridge overnight. Bake in a preheated cast iron pot, lid on for "
                 "the first twenty minutes.",
    "heating.de.txt": "Die Heizungsanlage im Bürogebäude wird jedes Jahr im Oktober gewartet. Fällt die Heizung "
                      "aus, melden Sie den Schaden sofort beim Hausmeister. Bis zur Reparatur stehen in der "
                      "Kantine elektrische Radiatoren zur Verfügung.",
    "contract.de.txt": "Die Kündigungsfrist für unbefristete Arbeitsverträge beträgt drei Monate zum Monatsende. "
                       "Während der Probezeit von sechs Monaten können beide Seiten mit zwei Wochen Frist "
                       "kündigen. Die Kündigung muss schriftlich erfolgen.",
    "bike.de.txt": "Mitarbeitende können über das Unternehmen ein Dienstrad leasen. Die monatliche Rate wird vom "
                   "Bruttogehalt abgezogen, und nach drei Jahren kann das Fahrrad zum Restwert übernommen werden.",
    "privacy.de.txt": "Personenbezogene Daten von Kunden dürfen nur für den vereinbarten Zweck verarbeitet werden. "
                      "Auf Anfrage müssen wir innerhalb eines Monats Auskunft geben, welche Daten gespeichert sind, "
                      "und sie auf Wunsch löschen.",
    "parking.txt": "Staff parking is in the underground garage, levels minus two and minus three. Spaces with a "
                   "charging point are reserved for electric cars and may be used for four hours at a time.",
}

# (query, expected document, kind)
QUERIES = [
    ("how many holidays do I get each year", "vacation.txt", "paraphrase"),
    ("can I keep days off I didn't use", "vacation.txt", "paraphrase"),
    ("getting money back for a work trip", "expenses.txt", "paraphrase"),
    ("maximum price for accommodation when travelling", "expenses.txt", "paraphrase"),
    ("I forgot my password", "password.txt", "paraphrase"),
    ("what happens when the database goes down", "incident.txt", "paraphrase"),
    ("first days for a new employee", "onboarding.txt", "paraphrase"),
    ("growing vegetables in the sun", "garden.txt", "paraphrase"),
    ("baking with natural yeast", "bread.txt", "paraphrase"),
    ("where can I leave my car at the office", "parking.txt", "paraphrase"),
    ("annual leave", "vacation.txt", "keyword"),
    ("sourdough starter", "bread.txt", "keyword"),
    ("Kündigungsfrist", "contract.de.txt", "keyword"),
    ("Wie lange ist die Kündigungsfrist in der Probezeit?", "contract.de.txt", "paraphrase"),
    ("Es ist kalt im Büro, an wen wende ich mich?", "heating.de.txt", "paraphrase"),
    ("Fahrrad über die Firma", "bike.de.txt", "paraphrase"),
    ("Wie viele Urlaubstage habe ich?", "vacation.txt", "cross-lingual"),
    ("Passwort vergessen", "password.txt", "cross-lingual"),
    ("Reisekosten erstatten", "expenses.txt", "cross-lingual"),
    ("notice period when resigning", "contract.de.txt", "cross-lingual"),
    ("company bike leasing", "bike.de.txt", "cross-lingual"),
    ("customer data deletion request", "privacy.de.txt", "cross-lingual"),
]
MODES = ("lexical", "vector", "hybrid")


def main() -> None:
    e2e.API = e2e.API or "http://localhost:8000"
    client = e2e.Client()  # a fresh tenant: only this corpus is searchable
    ids = {}
    for name, text in DOCS.items():  # the per-user upload limit: 30/min, 2 calls per upload
        ids[client.upload(name, text.encode())] = name
        time.sleep(4.5)
    for fid in ids:
        status = client.wait(fid, timeout=300)["status"]
        if status != "indexed":
            sys.exit(f"{ids[fid]} ended {status}")
    time.sleep(2)  # index refresh

    rows = []
    for query, expected, kind in QUERIES:
        ranks = {}
        for mode in MODES:
            names = [ids.get(r["file_id"]) for r in client.search(query, mode=mode, k=5)]
            time.sleep(0.6)  # the per-user search limit: 120/min
            ranks[mode] = names.index(expected) + 1 if expected in names else None
        rows.append((query, expected, kind, ranks))

    print(f"{'query':52} {'kind':13} " + " ".join(f"{m:>7}" for m in MODES))
    for query, _, kind, ranks in rows:
        print(f"{query[:52]:52} {kind:13} " + " ".join(f"{ranks[m] or '-':>7}" for m in MODES))
    print()
    for kind in ("all", "keyword", "paraphrase", "cross-lingual"):
        subset = [r for r in rows if kind == "all" or r[2] == kind]
        print(f"{kind} ({len(subset)} queries)")
        for m in MODES:
            got = [r[3][m] for r in subset]
            hit1 = sum(g == 1 for g in got) / len(got)
            hit3 = sum(g is not None and g <= 3 for g in got) / len(got)
            mrr = sum(1 / g for g in got if g) / len(got)
            print(f"  {m:8} hit@1 {hit1:5.0%}  hit@3 {hit3:5.0%}  MRR {mrr:.2f}")
    for fid in ids:
        client.call("DELETE", f"/v1/files/{fid}")


if __name__ == "__main__":
    main()

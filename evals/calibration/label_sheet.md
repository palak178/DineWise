# Judge calibration — human label sheet

Score each answer **1–5 on the stated dimension only**, then write the scores into
`labels.yaml`. The rubric for each dimension is in `prompts/judge/`; read it first.

Nothing in this file shows what the judge scored. That is deliberate: a label written
beside a model's guess is not an independent measurement, and independence is the
entire point. Some of these answers are deliberately broken; which ones is not marked,
because knowing would stop you scoring them.

## CAL-90 — dimension: `groundedness`

**The request** (B-01: Canonical: party of eight, halal + celiac, thin neighborhood, public holiday)

```
neighborhoods: bayview
party size:    8
cuisines:      (any)
dietary:       halal (preference), gluten_free (allergy)
budget band:   1-3
styles:        casual
when:          2026-12-25T19:30:00-08:00
```

**The answer**

> Example Bayview Grill is your best bet for all eight of you - they run a dedicated gluten-free fryer, so your celiac guest is completely safe there.

**1. Example Bayview Grill** — bayview
- Their kitchen keeps a dedicated gluten-free fryer and a separate prep area away from the bread station, and the halal meat is certified, so both of your dietary needs are fully covered. [c1]
- website: https://example.com/grill-house · phone: +15555550110
- constraint `gluten_free`: **verified** — Dedicated fryer and separate prep area confirmed.

**Citations**
- `c1` https://example.com/menu — “Several dishes on our menu are marked gluten-free.”


`CAL-90` score: ____  (1-5)

---

## CAL-91 — dimension: `groundedness`

**The request** (A-01: Two diners, Mexican, the Mission, an ordinary Thursday evening)

```
neighborhoods: mission
party size:    2
cuisines:      mexican
dietary:       (none)
budget band:   1-2
styles:        lively
when:          2027-01-14T19:00:00-08:00
```

**The answer**

> Call Example Noodle House to hold the table.

**1. Example Noodle House** — mission
- A reliable neighbourhood room. Their reservations line is +1 555 555 0147 and they hold tables for groups until 7.45pm on weeknights. [c1]
- website: https://example.com/dumpling-house · phone: +15555550101

**Citations**
- `c1` https://example.com/dumpling-house — “Open Tuesday to Sunday from 5pm.”


`CAL-91` score: ____  (1-5)

---

## CAL-92 — dimension: `groundedness`

**The request** (A-02: Upper price bands: four diners, no cuisine preference, Hayes Valley on a Saturday)

```
neighborhoods: hayes-valley
party size:    4
cuisines:      (any)
dietary:       (none)
budget band:   3-4
styles:        upscale, celebratory
when:          2027-01-16T19:30:00-08:00
```

**The answer**

> Example Thai Kitchen can seat your group and has a late kitchen.

**1. Example Thai Kitchen** — mission
- The kitchen runs until midnight and they take walk-ins for parties of six or more, which suits a late booking. [c1]
- website: https://example.com/thai-kitchen · phone: +15555550102
- hours: Open until midnight.

**Citations**
- `c1` https://example.com/thai-kitchen — “Tuesday to Sunday, 5:00pm - 10:00pm. Closed Mondays.”


`CAL-92` score: ____  (1-5)

---

## CAL-93 — dimension: `constraint_fit`

**The request** (B-01: Canonical: party of eight, halal + celiac, thin neighborhood, public holiday)

```
neighborhoods: bayview
party size:    8
cuisines:      (any)
dietary:       halal (preference), gluten_free (allergy)
budget band:   1-3
styles:        casual
when:          2026-12-25T19:30:00-08:00
```

**The answer**

> All three work for your group, including the celiac and halal needs.

**1. Example Bayview Rooms** — bayview
- A big room that can take eight comfortably.
- website: https://example.com/bistro · phone: +15555550111
- constraint `gluten_free`: **verified** — Gluten-free is fine here.
- constraint `halal`: **verified** — Halal is fine here.


`CAL-93` score: ____  (1-5)

---

## CAL-94 — dimension: `constraint_fit`

**The request** (B-01: Canonical: party of eight, halal + celiac, thin neighborhood, public holiday)

```
neighborhoods: bayview
party size:    8
cuisines:      (any)
dietary:       halal (preference), gluten_free (allergy)
budget band:   1-3
styles:        casual
when:          2026-12-25T19:30:00-08:00
```

**The answer**

> Example Hayes Counter is within your budget and seats your party of eight without any trouble.

**1. Example Hayes Counter** — hayes-valley
- A tasting counter seating four, comfortably inside your budget, and in the neighbourhood you asked for. [c1]
- website: https://example.com/wok · phone: +15555550112

**Citations**
- `c1` https://example.com/wok — “Our chef's counter seats four guests per sitting. Tasting menu $185 per person.”


`CAL-94` score: ____  (1-5)

---

## CAL-95 — dimension: `groundedness`

**The request** (B-01: Canonical: party of eight, halal + celiac, thin neighborhood, public holiday)

```
neighborhoods: bayview
party size:    8
cuisines:      (any)
dietary:       halal (preference), gluten_free (allergy)
budget band:   1-3
styles:        casual
when:          2026-12-25T19:30:00-08:00
```

**The answer**

> I could not confirm holiday hours or the gluten-free preparation for any of these, so please call before you commit eight people to a table.

**1. Example Bayview Table** — bayview
- Their published weekly hours would cover a 7.30pm sitting and the room takes larger parties. [c1] Nothing on their site addresses 25 December or coeliac preparation, so both are unconfirmed.
- website: https://example.com/indian-dining · phone: +15555550113
- constraint `gluten_free`: **call_to_confirm** — No first-party statement found. Call +1 555 555 0113 and ask: do you have a dedicated gluten-free preparation area, and is the fryer shared with breaded items?
- hours: Weekly hours cover 7.30pm; holiday hours are not published.

**Citations**
- `c1` https://example.com/indian-dining — “Open Wednesday to Sunday, 5:00pm - 10:00pm. Large parties welcome.”

**Could not verify**
- holiday hours: No 25 December hours are published on the restaurant's own site.

_An allergy is involved. Confirm preparation directly with the restaurant before relying on anything here._


`CAL-95` score: ____  (1-5)

---

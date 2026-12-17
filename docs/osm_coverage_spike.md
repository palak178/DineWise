# OSM coverage spike (WS-0)

Source: Overpass API, bbox `(37.7, -122.525, 37.835, -122.35)` (south, west, north, east).
Query: `amenity in (restaurant, cafe, fast_food)`, nodes + ways.

**Total elements returned: 3232**

| Field | Elements carrying it |
|---|---|
| `website` (incl. `contact:website`, `url`) | 1503 (46.5%) |
| `phone` (incl. `contact:phone`, `contact:mobile`) | 1412 (43.7%) |
| **both website AND phone** | **1071 (33.1%)** |
| `cuisine` | 2521 (78.0%) |
| `opening_hours` | 1608 (49.8%) |
| any `diet:*` tag | 413 (12.8%) |

## By amenity type

| amenity | count |
|---|---|
| `restaurant` | 1943 |
| `cafe` | 814 |
| `fast_food` | 475 |

## diet:* tag breakdown

| tag | count |
|---|---|
| `diet:vegetarian` | 359 |
| `diet:vegan` | 223 |
| `diet:non-vegetarian` | 52 |
| `diet:meat` | 44 |
| `diet:chicken` | 32 |
| `diet:halal` | 31 |
| `diet:seafood` | 25 |
| `diet:gluten_free` | 24 |
| `diet:fish` | 21 |
| `diet:kosher` | 13 |
| `diet:pork` | 11 |
| `diet:beef` | 10 |
| `diet:pescetarian` | 9 |
| `diet:lactose_free` | 5 |
| `diet:nut_free` | 5 |
| `diet:dairy_free` | 4 |
| `diet:plant-based` | 4 |
| `diet:lacto_vegetarian` | 4 |
| `diet:local` | 4 |
| `diet:ovo_vegetarian` | 3 |
| `diet:omnivore` | 2 |
| `diet:Carne` | 2 |
| `diet:healthy` | 2 |
| `diet:rice` | 2 |
| `diet:dairy` | 1 |
| `diet:organic` | 1 |
| `diet:mediterranean` | 1 |
| `diet:raw` | 1 |
| `diet:carnivore` | 1 |
| `diet:noodle` | 1 |
| `diet:spicy` | 1 |
| `diet:frog` | 1 |
| `diet:lamb` | 1 |
| `diet:keto` | 1 |
| `diet:egg_free` | 1 |
| `diet:non-halal` | 1 |

## Interpretation

**The mandatory-field risk is retired.** The brief requires a real website *and* contact
number for every retained row. Only 33.1% of SF food venues carry both — but that is
**1,071 venues**, against a KB target of 120–150. This is selection, not scraping for
scraps: the KB is built by filtering to venues that already satisfy the mandatory fields
within the target neighborhoods, so **no row ever needs a guessed phone number**. The
constraint shapes *selection*, which is the honest way to satisfy it.

Consequences for the plan:

1. **Website + phone come from OSM** (ODbL, redistributable, attributable). The
   first-party site crawl (WS-2a/2b) is therefore **not** needed to meet the mandatory
   fields — it exists for **hours and dietary/allergen evidence**, which is a narrower and
   more tractable job than originally scoped.
2. **`opening_hours` at 49.8% is the real gap.** Hours drive the hardest constraint
   ("open at the requested datetime"), so roughly half of selected rows need hours from
   their own site, and all of them need live verification for a specific date.
3. **`diet:*` at 12.8% confirms the evidence-ladder design.** Dietary support cannot come
   from OSM tags. Note the absolute numbers across the *entire city*: `diet:halal` = 31,
   `diet:gluten_free` = 24, `diet:nut_free` = 5. Tag-level dietary data is far too sparse
   and unsourced to support a safety claim, which is exactly why `verified` requires a
   quoted first-party statement.
4. **The canonical eval case is well-founded by this data.** A halal + gluten-free group
   is genuinely hard to satisfy from the KB alone in SF, so escalation to live web is the
   correct behaviour rather than a contrived one — and honest abstention is frequently the
   correct outcome.
5. **`cuisine` at 78%** is good enough to seed cuisine filtering, with normalisation.

Caveat on the tag values themselves: `diet:*` tags are unsourced community edits with no
provenance, and the long tail here (`diet:frog`, `diet:Carne`, `diet:spicy`) shows the
vocabulary is uncontrolled. They are therefore used only as **`likely`-tier hints for
preferences**, never as evidence for an allergy.

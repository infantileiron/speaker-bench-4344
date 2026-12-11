"""Reception shift readings and staffing.

A shift pins exactly one roster release, so every lookup in the shift resolves
against the same names.  Each lookup by a desk issues a receipt (回条).  The
ticket printed by that desk is the durable identity of one guest *at that
desk*:

* retrying a lookup with the original ticket returns the first receipt and
  never adds a guest, even after the process restarts;
* the same ticket number printed by two desks is two guests;
* two guests who asked an identical question are still two guests;
* reprinting a receipt never adds a guest and never changes a reading.

Old-desk receipts are the awkward part.  Two of them report "no such guest"
and carry no ticket.  Nothing can say whether they came from one guest or
from two, so the shift card reports the lowest and highest blank ratios the
existing receipts support rather than inventing one number.
"""

from uuid import uuid4

from app import policies, releases
from app.errors import BusinessError, Conflict, Missing
from app.jsoncodec import digest, dump, integer, load, object_value, text
from app.search import context_for, execute

PERCENT = 10000  # basis points
DEFAULT_THRESHOLD_BP = 4500
DEFAULT_LEGACY_DESKS = ("old", "旧台")
DEFAULT_PREFERENCE = "inquiry"
POSTS = {"inquiry": "问询处", "entrance": "入口"}


def _desk_list(value, name):
    if value is None:
        return []
    if not isinstance(value, (list, tuple)) or len(value) > 32:
        raise BusinessError(f"{name} must be a list of desk names")
    return [text(item, name, 80) for item in value]


def _body(payload):
    return object_value(payload, "reception payload")


def _shift_view(row, created=None):
    view = {"shift": row["shift"],
            "roster": {"generation": row["roster_generation"], "revision": row["roster_revision"],
                       "checksum": row["roster_checksum"]},
            "threshold_bp": row["threshold_bp"], "preference": row["preference"],
            "legacy_desks": load(row["legacy_desks"])}
    if created is not None:
        view["created"] = created
    return view


def open_shift(db, payload):
    """Open one shift against one roster release; reopening is idempotent."""
    payload = _body(payload)
    shift_id = text(payload.get("shift"), "shift", 80)
    threshold = integer(payload.get("threshold_bp", DEFAULT_THRESHOLD_BP), "threshold_bp", 0, PERCENT)
    preference = payload.get("preference", DEFAULT_PREFERENCE)
    if preference not in POSTS:
        raise BusinessError("preference must be entrance or inquiry")
    expected = payload.get("expected_generation")
    release = releases.require_generation(db, expected) if expected is not None else releases.active(db)
    if release is None:
        raise Missing("Publish a catalog before opening a reception shift")
    legacy_desks = _desk_list(payload.get("legacy_desks"), "legacy desk") or list(DEFAULT_LEGACY_DESKS)
    row = db.execute("SELECT * FROM reception_shifts WHERE shift=?", (shift_id,)).fetchone()
    if row is not None:
        if (row["roster_generation"], row["roster_checksum"], row["threshold_bp"],
                load(row["legacy_desks"])) != (release["generation"], release["checksum"], threshold,
                                               legacy_desks):
            raise Conflict("Shift already open with a different roster or threshold",
                           details={"shift": shift_id, "roster_generation": row["roster_generation"]})
        return _shift_view(row, created=False)
    db.execute("INSERT INTO reception_shifts(shift,roster_generation,roster_revision,roster_checksum,"
               "threshold_bp,preference,legacy_desks) VALUES (?,?,?,?,?,?,?)",
               (shift_id, release["generation"], release["revision"], release["checksum"], threshold,
                preference, dump(legacy_desks)))
    return _shift_view(db.execute("SELECT * FROM reception_shifts WHERE shift=?", (shift_id,)).fetchone(),
                       created=True)


def require_shift(db, shift_id):
    shift_id = text(shift_id, "shift", 80)
    row = db.execute("SELECT * FROM reception_shifts WHERE shift=?", (shift_id,)).fetchone()
    if row is None:
        raise Missing("Reception shift does not exist")
    return row


def _legacy(shift, desk):
    names = load(shift["legacy_desks"])
    folded = desk.casefold()
    return desk in names or folded in {name.casefold() for name in names}


def _receipt(row, retried=False):
    items = load(row["items"])
    return {"receipt": row["id"], "shift": row["shift"], "desk": row["desk"], "ticket": row["ticket"],
            "found": bool(row["found"]), "items": items, "retried": retried,
            "reprints": row["reprints"], "seq": row["seq"]}


def _ticket(payload):
    raw = payload.get("ticket")
    return None if raw is None else text(raw, "ticket", 80)


def _saved(db, shift_id, desk, ticket):
    if ticket is None:
        return None
    return db.execute("SELECT * FROM reception_receipts WHERE shift=? AND desk=? AND ticket=?",
                      (shift_id, desk, ticket)).fetchone()


def _insert(db, shift, desk, ticket, found, items, query_digest, receipt=None):
    receipt = receipt or uuid4().hex
    db.execute("INSERT INTO reception_receipts(id,shift,desk,ticket,legacy,found,items,query_digest) "
               "VALUES (?,?,?,?,?,?,?,?)",
               (receipt, shift["shift"], desk, ticket, int(_legacy(shift, desk)), found,
                dump(items), query_digest))
    return _receipt(db.execute("SELECT * FROM reception_receipts WHERE id=?", (receipt,)).fetchone())


def _require_ticket(shift, desk, ticket):
    # The new desks always print their own ticket, and that ticket is what
    # keeps "新台来客" an exact head count.  Old-desk receipts are the only
    # ones allowed to arrive without one.
    if ticket is None and not _legacy(shift, desk):
        raise BusinessError("New-desk receipts must carry the desk ticket")


def lookup(db, actor, payload):
    """A desk asks for a guest; retrying with the original ticket is free."""
    payload = _body(payload)
    shift = require_shift(db, payload.get("shift"))
    desk = text(payload.get("desk"), "desk", 80)
    ticket = _ticket(payload)
    _require_ticket(shift, desk, ticket)
    query = object_value(payload.get("query"), "query")
    query_digest = digest(query)
    saved = _saved(db, shift["shift"], desk, ticket)
    if saved is not None:
        if saved["query_digest"] != query_digest:
            raise Conflict("Ticket already holds a different lookup", details={"receipt": saved["id"]})
        return _receipt(saved, retried=True)
    release = releases.get_release(db, shift["roster_generation"])
    rows = releases.checked_snapshot(db, release)
    policy = policies.get(db, shift["roster_revision"])
    result = object_value(execute(query, [body for _, _, body in rows], policy,
                                  context_for(actor, release, query)), "result")
    items = list(dict.fromkeys(item["id"] for item in result.get("items", [])))
    return _insert(db, shift, desk, ticket, bool(items), items, query_digest)


def record(db, payload):
    """Enter an already-issued receipt from an offline desk into the shift."""
    payload = _body(payload)
    shift = require_shift(db, payload.get("shift"))
    desk = text(payload.get("desk"), "desk", 80)
    ticket = _ticket(payload)
    _require_ticket(shift, desk, ticket)
    receipt = text(payload.get("receipt"), "receipt", 80)
    found = payload.get("found")
    if type(found) is not bool:
        raise BusinessError("found must be boolean")
    query = object_value(payload.get("query"), "query")
    query_digest = digest(query)
    items = payload.get("items", [])
    if not isinstance(items, list) or any(not isinstance(item, str) or not item for item in items):
        raise BusinessError("items must be a list of result ids")
    if found != bool(items):
        raise BusinessError("found must match whether items is empty")
    saved = db.execute("SELECT * FROM reception_receipts WHERE id=?", (receipt,)).fetchone()
    if saved is not None:
        if (saved["shift"], saved["desk"], saved["ticket"], bool(saved["found"]),
                saved["query_digest"]) != (shift["shift"], desk, ticket, found, query_digest):
            raise Conflict("Receipt id already holds different content", details={"receipt": receipt})
        return _receipt(saved, retried=True)
    if _saved(db, shift["shift"], desk, ticket) is not None:
        raise Conflict("Ticket is already held by another receipt on this desk")
    return _insert(db, shift, desk, ticket, found, items, query_digest, receipt)


def reprint(db, payload):
    """Reprinting is idempotent with respect to every reading on the card."""
    payload = _body(payload)
    shift = require_shift(db, payload.get("shift"))
    receipt = text(payload.get("receipt"), "receipt", 80)
    row = db.execute("SELECT * FROM reception_receipts WHERE id=?", (receipt,)).fetchone()
    if row is None:
        raise Missing("Receipt does not exist")
    if row["shift"] != shift["shift"]:
        raise Conflict("Receipt belongs to another shift")
    db.execute("UPDATE reception_receipts SET reprints=reprints+1 WHERE id=?", (receipt,))
    return _receipt(db.execute("SELECT * FROM reception_receipts WHERE id=?", (receipt,)).fetchone(),
                    retried=True)


def _facts(db, shift):
    """Read every receipt of the shift in one ordered pass.

    Receipts are grouped by desk family and result.  Inside one cell, ticketed
    receipts are already fixed, distinct guests; each ticketless receipt may
    either be a copy of a guest in the same cell or a guest of its own.
    """
    rows = db.execute("SELECT desk,ticket,legacy,found FROM reception_receipts "
                      "WHERE shift=? ORDER BY seq", (shift["shift"],)).fetchall()
    seen, cells = set(), {}
    for row in rows:
        family = "legacy" if row["legacy"] else "new"
        result = "found" if row["found"] else "blank"
        cell = cells.setdefault((family, result), {"ticketed": 0, "ticketless": 0})
        if row["ticket"] is not None:
            # One desk ticket is one guest, even across a retry.
            if (row["desk"], row["ticket"]) not in seen:
                seen.add((row["desk"], row["ticket"]))
                cell["ticketed"] += 1
        else:
            cell["ticketless"] += 1
    return {"receipts": len(rows), "cells": cells,
            "legacy_receipts": sum(1 for row in rows if row["legacy"])}


def _cell_range(cell):
    """Fewest/most guests a cell can stand for.

    A ticketless receipt is a copy of another guest when its cell already has
    a guest with the same result; otherwise it may be a new guest.  Ticketless
    receipts in one cell can always all be the same copy.
    """
    ticketed, ticketless = cell["ticketed"], cell["ticketless"]
    if ticketed:
        return ticketed, ticketed + ticketless
    return (1 if ticketless else 0), ticketless


def _region(facts, side):
    """Sum the per-cell ranges for one desk family or for the whole shift."""
    totals = {"new": {"blank": [0, 0], "found": [0, 0]},
              "legacy": {"blank": [0, 0], "found": [0, 0]}}
    for (family, result), cell in facts["cells"].items():
        low, high = _cell_range(cell)
        totals[family][result][0] += low
        totals[family][result][1] += high
    if side != "all":
        return totals[side]
    return {result: [sum(family[result][index] for family in totals.values())
                     for index in (0, 1)] for result in ("blank", "found")}


def _guests(region):
    return {"min": region["blank"][0] + region["found"][0],
            "max": region["blank"][1] + region["found"][1]}


def _blank(region):
    return {"min": region["blank"][0], "max": region["blank"][1]}


def _ratio(region):
    """Lowest and highest blank ratio the receipts can support.

    Adding a blank guest raises both the numerator and the denominator, while
    adding a found guest raises only the denominator.  The lowest ratio pairs
    the fewest blank guests with the most found guests; the highest ratio does
    the opposite.
    """
    blank_low, blank_high = region["blank"]
    found_low, found_high = region["found"]
    low_num, low_den = blank_low, blank_low + found_high
    high_num, high_den = blank_high, blank_high + found_low
    if low_den == 0:
        return {"min_bp": None, "max_bp": None, "min_percent": None, "max_percent": None,
                "exact": True, "min_num": 0, "min_den": 1, "max_num": 0, "max_den": 1}
    exact = low_num * high_den == high_num * low_den
    if exact:
        # Report the single supported value, rounded to the nearest 0.01%.
        percent = round(low_num * 100 / low_den, 2)
        low_bp = high_bp = round(low_num * PERCENT / low_den)
        return {"min_bp": low_bp, "max_bp": high_bp, "min_percent": percent, "max_percent": percent,
                "exact": True, "min_num": low_num, "min_den": low_den,
                "max_num": high_num, "max_den": high_den}
    # An interval is reported conservatively: the floor of the lowest ratio and
    # the ceiling of the highest, so neither endpoint overstates the evidence.
    low_bp = low_num * PERCENT // low_den
    high_bp = -(-high_num * PERCENT // high_den)
    return {"min_bp": low_bp, "max_bp": high_bp,
            "min_percent": low_bp / 100, "max_percent": high_bp / 100,
            "exact": False, "min_num": low_num, "min_den": low_den,
            "max_num": high_num, "max_den": high_den}


def _assignment(ratio, threshold, preference):
    rate = round(threshold / 100, 2)
    if ratio["min_bp"] is None:
        return {"post": preference, "rule": "no_guests", "favored": None, "deferred": None,
                "deferral_minutes": 0,
                "basis": "本班尚无来宾回条，开门前按默认机动岗位派人。"}
    # Compare exact fractions, not the rounded percentages, so a value sitting
    # precisely on the threshold lands on the "达到" side.
    min_at_or_above = ratio["min_num"] * PERCENT >= threshold * ratio["min_den"]
    max_below = ratio["max_num"] * PERCENT < threshold * ratio["max_den"]
    if ratio["exact"]:
        post = "inquiry" if min_at_or_above else "entrance"
        return {"post": post, "rule": "exact_ratio", "favored": None, "deferred": None,
                "deferral_minutes": 0,
                "basis": "全班扑空比例为 {0}%，{1} {2}% 门槛，按实际比例派人。".format(
                    ratio["min_percent"], "达到" if min_at_or_above else "低于", rate)}
    if min_at_or_above:
        return {"post": "inquiry", "rule": "above_interval", "favored": None, "deferred": None,
                "deferral_minutes": 0,
                "basis": "现有回条支持的最低扑空比例 {0}% 已达到 {1}% 门槛。".format(
                    ratio["min_percent"], rate)}
    if max_below:
        return {"post": "entrance", "rule": "below_interval", "favored": None, "deferred": None,
                "deferral_minutes": 0,
                "basis": "现有回条支持的最高扑空比例 {0}% 仍低于 {1}% 门槛。".format(
                    ratio["max_percent"], rate)}
    deferred = "entrance" if preference == "inquiry" else "inquiry"
    return {"post": preference, "rule": "interval_straddles_threshold",
            "favored": preference, "deferred": deferred, "deferral_minutes": 30,
            "basis": "全班扑空比例在 {0}% 至 {1}% 之间，{2}% 门槛落在区间内；"
                     "人数无法确定，开门前按{3}优先派人，让{4}等 {5} 分钟。".format(
                         ratio["min_percent"], ratio["max_percent"], rate,
                         POSTS[preference], POSTS[deferred], 30)}


def _range(values):
    return {"min": values["min"], "max": values["max"], "exact": values["min"] == values["max"]}


def card(db, payload):
    """Return the shift card from one consistent read of the receipts."""
    shift = require_shift(db, _body(payload).get("shift"))
    facts = _facts(db, shift)
    new, legacy = _region(facts, "new"), _region(facts, "legacy")
    whole = _region(facts, "all")
    ratio = _ratio(whole)
    assignment = _assignment(ratio, shift["threshold_bp"], shift["preference"])
    new_guests, legacy_guests = _range(_guests(new)), _range(_guests(legacy))
    new_blank, legacy_blank = _range(_blank(new)), _range(_blank(legacy))
    display = ("—" if ratio["min_percent"] is None else
               f"{ratio['min_percent']}%" if ratio["exact"] else
               f"{ratio['min_percent']}%～{ratio['max_percent']}%")
    return {
        "shift": shift["shift"],
        "roster": {"generation": shift["roster_generation"], "revision": shift["roster_revision"],
                   "checksum": shift["roster_checksum"]},
        "threshold_bp": shift["threshold_bp"],
        "receipts": facts["receipts"],
        "guests": _range(_guests(whole)),
        "blank": _range(_blank(whole)),
        "blank_ratio": {"min_bp": ratio["min_bp"], "max_bp": ratio["max_bp"],
                        "min_percent": ratio["min_percent"], "max_percent": ratio["max_percent"],
                        "exact": ratio["exact"], "display": display},
        # The new desks always print a ticket, so their head count is exact.
        "new_desk": {"guests": new_guests["max"], "exact": new_guests["exact"],
                     "min": new_guests["min"], "max": new_guests["max"], "blank": new_blank},
        "legacy": {"guests": legacy_guests, "blank": legacy_blank,
                   "receipts": facts["legacy_receipts"]},
        "post": assignment["post"],
        "post_label": POSTS[assignment["post"]],
        "assignment": {**assignment, "post_label": POSTS[assignment["post"]],
                       "threshold_bp": shift["threshold_bp"], "preference": shift["preference"],
                       "min_bp": ratio["min_bp"], "max_bp": ratio["max_bp"],
                       "min_percent": ratio["min_percent"], "max_percent": ratio["max_percent"],
                       "exact": ratio["exact"]},
        # Labels read directly off the printed shift card.
        "新台来客": new_guests["max"],
        "全班扑空比例": {"最低": ratio["min_percent"], "最高": ratio["max_percent"],
                    "确切": ratio["exact"], "显示": display},
        "机动岗位": POSTS[assignment["post"]],
    }

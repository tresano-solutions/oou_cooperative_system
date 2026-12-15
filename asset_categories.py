"""Appliance categories ("types").

A category is not a table of its own: it is the text on a library item (`asset_catalogue`) and on the
campaign products copied from it (`asset_products`). Every dropdown and filter therefore has to read
the same places, and has to treat "television" and "Television " as one category. They all come
through here, so a category an admin has just created shows up wherever categories are chosen."""

OTHER = 'Other'


def tidy(text):
    return ' '.join(str(text or '').split())


def all_categories(db, active_only=False):
    """Every category in use, each spelled once, in alphabetical order.

    `active_only` is for what a member may choose from: categories of library items an admin has
    switched off are left out unless a campaign is still listing that category."""
    sources = ["SELECT category FROM asset_catalogue" + (" WHERE is_active=1" if active_only else ''),
               "SELECT category FROM asset_products WHERE status='active'"]
    seen = {}
    for sql in sources:
        for row in db.execute(sql).fetchall():
            name = tidy(row['category'])
            if name:
                seen.setdefault(name.lower(), name)
    return sorted(seen.values(), key=str.lower)


def canonical(db, text):
    """The category as the cooperative already spells it (so a new library item never splits an
    existing category by capital letters or stray spaces), or the tidied text if it is new."""
    name = tidy(text)
    for existing in all_categories(db):
        if existing.lower() == name.lower():
            return existing
    return name

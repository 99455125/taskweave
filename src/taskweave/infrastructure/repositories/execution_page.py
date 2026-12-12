"""Bound parameters for the shared chronological task/combination history cursor."""
from taskweave.core.validation import dumps


def page_sql(page, clauses, args, *, uid, stamp, owner, name):
    # SQL expressions come from the two fixed repository callers.
    for key, column in [('owners', owner), ('statuses', 'r.status')]:
        if page.get(key):
            clauses.append(f"({column}) IN (SELECT value FROM json_each(?))")
            args.append(dumps(page[key]))
    search = page.get('search', '').strip().casefold()
    if search:
        clauses.append(f"(instr(taskweave_casefold({name}),?) OR instr(taskweave_casefold({uid}),?))")
        args.extend((search, search))
    order_key = f"coalesce({stamp},'')"
    before = page.get('before')
    if before is not None:
        clauses.append(f"({order_key},{uid}) < (?,?)")
        args.extend(before)
    args.append(page['limit'])
    return f" ORDER BY {order_key} DESC,{uid} DESC LIMIT ?"

"""Render stored calculation lines; never infer charges from today's Setup."""
from decimal import Decimal
from .app import esc


def price_breakdown(snapshot, final_total, *, manual=0, reason=''):
    lines = [line for line in snapshot.get('lines',[]) if isinstance(line,dict)]
    final = Decimal(str(final_total)).quantize(Decimal('0.01'))
    manual = Decimal(str(manual or 0)).quantize(Decimal('0.01'))
    body = '<div class="element-price-breakdown"><h4>Price breakdown</h4>'
    if not lines:
        return body+'<p>Detailed calculation is not available in this stored snapshot. Recalculate this Element to obtain a complete breakdown.</p></div>'
    body += '<table><thead><tr><th>Item</th><th>Calculation</th><th>Amount</th></tr></thead><tbody>'
    total = Decimal('0'); has_duration = False
    for line in lines:
        amount = Decimal(str(line.get('amount') or 0)).quantize(Decimal('0.01'))
        total += amount
        has_duration = has_duration or line.get('item')=='Duration discount'
        shown = (f'-€{abs(amount):.2f}' if amount < 0 else f'€{amount:.2f}') if amount else 'Included'
        rule = str(line.get('rule') or '')
        # Free rows remain descriptive without displaying zero monetary charges.
        if not amount:
            import re
            rule = re.sub(r'€0\.00', 'included', rule)
        detail = esc(rule)
        for part in line.get('rate_parts',[]):
            detail += ('<br>Rate detail: ' + esc(part['season']) + ': ' + esc(part['first_charge_date'])
                       + ' to ' + esc(part['last_charge_date']) + f'; {int(part["units"])} charge date(s) @ €{float(part["rate"]):.2f}'
                       + (f' × {int(part["people_factor"])} people' if int(part.get('people_factor',1))!=1 else '')
                       + f' = €{float(part["amount"]):.2f}')
        body += f'<tr><td>{esc(line.get("item", ""))}</td><td>{detail}</td><td>{shown}</td></tr>' 
    if manual:
        total -= manual
        body += f'<tr><td>Manual discount</td><td>{esc(reason)}</td><td>-€{manual:.2f}</td></tr>'
    body += f'<tr><th colspan="2">Element total</th><th>€{final:.2f}</th></tr></tbody></table>'
    if total != final:
        body += '<p class="error">The stored calculation lines do not reconcile to this total. Review and recalculate this Element before issuing a customer confirmation.</p>'
    if not has_duration:
        body += '<p class="muted">No duration discount applied in this stored calculation.</p>'
    if not manual:
        body += '<p class="muted">No manual discount applied.</p>'
    return body+'</div>'

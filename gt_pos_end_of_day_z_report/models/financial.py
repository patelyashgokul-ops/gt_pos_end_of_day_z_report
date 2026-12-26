from collections import Counter, defaultdict

from odoo.exceptions import AccessError, UserError, ValidationError


def tax_breakdown(order, currency, evidence):
    """Mirror pos.order pricing without calling its mutating totals method."""
    rows = []
    sign = -1 if order.is_refund_or_negative() else 1
    try:
        if order.lines:
            bases = order.lines._prepare_base_lines_for_taxes_computation()
            tax = order.env['account.tax']
            tax._add_tax_details_in_base_lines(bases, order.company_id)
            tax._round_base_lines_tax_details(bases, order.company_id)
            for base in bases:
                for item in base['tax_details']['taxes_data']:
                    record = item['tax']
                    rows.append((record.id, record.name, sign * item['base_amount_currency'],
                                 sign * item['tax_amount_currency']))
    except AccessError:
        raise
    except UserError:
        rows = []
        unavailable = True
    else:
        unavailable = False
    evidence.append(rows.copy())
    delta = currency.round(order.amount_tax - sum(row[3] for row in rows))
    if unavailable or delta:
        if unavailable or abs(delta) > currency.rounding:
            rows = [(False, order.env._('Unallocated historical tax'), 0, order.amount_tax)]
        else:
            rows.append((False, order.env._('Tax rounding difference'), 0, delta))
    return rows, 'tax' if unavailable or abs(delta) > currency.rounding else 'residual' if delta else None


def split_lines(order, totals, evidence):
    amounts = Counter()
    for line in order.lines.sorted('id'):
        linked = line.refunded_orderline_id.id
        negative = line.qty * line.price_unit < 0 or line.price_subtotal_incl < 0 or (
            not line.price_subtotal_incl and line.price_subtotal < 0)
        kind = 'refund' if negative else 'sales'
        amounts[kind + '_amount_included'] += abs(line.price_subtotal_incl)
        amounts[kind + '_amount_excluded'] += abs(line.price_subtotal)
        if negative and not linked:
            totals['unlinked_negative_count'] += 1
        if line._has_discount():
            totals['discount_amount'] += line._get_discount_amount_for_report()
        evidence.append((line.id, line.product_id.id, linked, line.qty, line.price_unit,
                         line.discount, line.price_subtotal, line.price_subtotal_incl,
                         sorted(line.tax_ids.ids)))
    totals.update(amounts)
    conflict = False
    for basis, actual in [('included', order.amount_total),
                          ('excluded', order.amount_total - order.amount_tax)]:
        totals['net_sales_' + basis] += actual
        difference = order.currency_id.round(
            actual - amounts['sales_amount_' + basis] + amounts['refund_amount_' + basis])
        totals['line_difference_' + basis] += difference
        conflict |= bool(difference)
    return amounts, conflict


def cashier(order):
    person = order.employee_id if 'employee_id' in order._fields else False
    person = person or order.user_id
    if not person:
        return 'unknown', order.env._('Unknown Cashier')
    return f'{person._name}:{person.id}', person.name


def tenders(order, payments, evidence):
    total = 0
    for payment in order.payment_ids.sorted('id'):
        method = payment.payment_method_id
        if payment.foreign_currency_id and payment.foreign_currency_id != order.currency_id:
            raise ValidationError(order.env._('Foreign currency payments are unsupported.'))
        row = payments.setdefault(method.id, dict(
            payment_method_id=method.id, payment_method_name_snapshot=method.name,
            method_type=method.type, incoming_amount=0, outgoing_amount=0, net_amount=0, payment_count=0))
        row['payment_count'] += 1
        row['incoming_amount'] += max(0, payment.amount)
        row['outgoing_amount'] += max(0, -payment.amount)
        row['net_amount'] += payment.amount
        total += payment.amount
        evidence.append((payment.id, method.id, payment.amount, payment.is_change,
                         payment.payment_date, payment.foreign_currency_id.id, payment.amount_currency))
    return total


def aggregate_orders(orders, currency, totals, evidence):
    payments, cashiers, taxes = {}, {}, {}
    periods = defaultdict(Counter)
    warnings = set()
    for order in orders:
        identity, name = cashier(order)
        evidence.append((order.id, order.state, order.date_order, order.session_id.id,
                         order.config_id.id, identity, order.fiscal_position_id.id, order.is_refund,
                         order.amount_total, order.amount_tax, order.amount_paid, order.amount_return))
        amounts, conflict = split_lines(order, totals, evidence)
        breakdown, uncertain = tax_breakdown(order, currency, evidence)
        for tax_id, label, base, amount in breakdown:
            row = taxes.setdefault((tax_id, label), dict(
                tax_id=tax_id, tax_name_snapshot=label, taxable_base=0, tax_amount=0))
            row['taxable_base'] += base
            row['tax_amount'] += amount
        totals['tax_amount'] += order.amount_tax
        row = cashiers.setdefault(identity, dict(
            cashier_identity=identity, cashier_name_snapshot=name,
            order_count=0, sales_amount=0, refund_amount=0, net_amount=0))
        row['order_count'] += 1
        row['sales_amount'] += amounts['sales_amount_included']
        row['refund_amount'] += amounts['refund_amount_included']
        row['net_amount'] += order.amount_total
        period = periods[order.session_id.id]
        period['count'] += 1
        period['amount'] += order.amount_total
        paid = tenders(order, payments, evidence)
        rounded = order._get_rounded_amount(order.amount_total)
        method = order.config_id.rounding_method
        evidence.append((rounded, order.config_id.cash_rounding, order.config_id.only_round_cash_method,
                         method.id, method.rounding, method.rounding_method))
        totals['rounding_adjustment'] += rounded - order.amount_total
        totals['payment_total'] += paid
        totals['payment_reconciliation_difference'] += paid - rounded
        if conflict:
            warnings.add('lines')
        if uncertain:
            warnings.add(uncertain)
        if not order.lines or not order.session_id or (not order.payment_ids and order.amount_total):
            warnings.add('missing')
        if not currency.is_zero(paid - rounded) or not currency.is_zero(paid - order.amount_paid):
            warnings.add('payment')
        if identity == 'unknown':
            warnings.add('unknown')
        if not currency.is_zero(rounded - order.amount_total):
            warnings.add('rounding')
    if totals['unlinked_negative_count']:
        warnings.add('negative')
    return {'tax': list(taxes.values()), 'cashier': list(cashiers.values()),
            'payment': list(payments.values())}, periods, warnings


def session_rows(sessions, periods, start, end, evidence):
    rows = []
    for session in sessions:
        period = periods[session.id]
        opened = session.start_at or session.create_date
        stopped = session.stop_at
        closed = session.state == 'closed'
        assigned = bool(closed and stopped and start <= stopped < end)
        controlled = bool(session.bank_statement_id or session.config_id.cash_control)
        cross = bool(opened < start or (stopped and stopped >= end)
                     or (not stopped and session.env.cr.now() >= end))
        row = dict(session_id=session.id, session_name_snapshot=session.name,
                   pos_config_id=session.config_id.id, pos_name_snapshot=session.config_id.name,
                   session_start=session.start_at, session_stop=stopped, session_state_snapshot=session.state,
                   period_order_count=period['count'], period_sales_amount=period['amount'],
                   cross_day_session=cross, cash_assigned_to_report=controlled and assigned,
                   cash_count_available=False, cash_status='na')
        if controlled:
            row['cash_status'] = 'open' if not closed else 'other' if stopped else 'missing'
        if controlled and assigned:
            info = session.gt_z_cash or {}
            moves = session.bank_statement_line_ids.sorted('id')
            evidence.append((session.bank_statement_id.id, info, session.closing_balance,
                             [(m.id, m.amount) for m in moves]))
            incoming = sum(m.amount for m in moves if (m.payment_ref or '').startswith(session.name + '-in-'))
            outgoing = -sum(m.amount for m in moves if (m.payment_ref or '').startswith(session.name + '-out-'))
            row.update(cash_status='missing', cash_in_amount=incoming, cash_out_amount=outgoing)
            if info.get('opening') is not None:
                row['opening_cash'] = info['opening']
            if info.get('expected') is not None:
                row['expected_closing_cash'] = info['expected']
            if (session.bank_statement_id and type(info.get('counted')) in (float, int)
                    and info.get('expected') is not None and info.get('opening') is not None
                    and session.currency_id.is_zero(info['counted'] - session.closing_balance)):
                row.update(cash_status='counted', cash_count_available=True,
                           actual_closing_cash=info['counted'],
                           cash_difference=session.currency_id.round(info['counted'] - info['expected']))
        rows.append(row)
    return rows

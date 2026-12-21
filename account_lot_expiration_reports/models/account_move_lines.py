# -*- coding: utf-8 -*-
import json
import logging
import math

from odoo import _, api, fields, models
from odoo.tools import float_compare, float_is_zero

_logger = logging.getLogger(__name__)


class AccountMoveLines(models.Model):
    _inherit = 'account.move.line'

    cantidad_lote = fields.Char(string='Cantidad Lote')

    @api.model_create_multi
    def create(self, vals_list):
        lines = super().create(vals_list)
        for line in lines.filtered(lambda row: row._needs_invoice_lot_trace()):
            # Only new invoice lines receive a snapshot. Never backfill legacy
            # invoices from today's stock, or copy another invoice's allocation.
            line.cantidad_lote = json.dumps(line._prepare_invoice_lot_trace(), sort_keys=True)
        return lines

    def _phantom_kit_bom(self):
        self.ensure_one()
        return self.product_id.bom_ids.filtered(lambda bom: bom.type == 'phantom')[:1]

    def _needs_invoice_lot_trace(self):
        """Kits are rendered from their components, never snapshot the kit."""
        self.ensure_one()
        return (
            self._is_invoice_lot_candidate()
            and self.product_id.tracking != 'none'
            and not self._phantom_kit_bom()
        )

    def _is_invoice_lot_candidate(self):
        self.ensure_one()
        return (
            self.move_id.move_type in ('out_invoice', 'out_refund')
            and self.display_type == 'product'
            and bool(self.product_id and self.product_uom_id)
            and not self.is_downpayment
            and (self.product_id.tracking != 'none' or bool(self._phantom_kit_bom()))
        )

    def _read_invoice_lot_trace(self):
        """Read only the versioned format; old name/quantity JSON is not proof."""
        self.ensure_one()
        try:
            trace = json.loads(self.cantidad_lote or '{}')
            if not isinstance(trace, dict) or trace.get('schema') != 'thiemed.invoice.lots/1':
                return None
            if (
                trace['product_id'] != self.product_id.id
                or trace['uom_id'] != self.product_uom_id.id
                or trace['move_type'] != self.move_id.move_type
                or trace['sale_line_ids'] != sorted(self.sale_line_ids.ids)
                or not math.isfinite(float(trace['quantity']))
                or float_compare(trace['quantity'], self.quantity, precision_rounding=self.product_uom_id.rounding)
            ):
                return None
            if trace['status'] == 'unknown':
                return trace
            if trace['status'] != 'known' or self.quantity < 0:
                return None
            rows = trace['lots']
            if len({row['lot_id'] for row in rows}) != len(rows):
                return None
            for row in rows:
                if not isinstance(row['lot_id'], int) or isinstance(row['lot_id'], bool):
                    return None
                lot = self.env['stock.lot'].browse(row['lot_id']).exists()
                if (
                    not lot or lot.product_id != self.product_id
                    or (lot.company_id and lot.company_id != self.company_id)
                    or not math.isfinite(float(row['quantity'])) or row['quantity'] < 0
                ):
                    return None
            if float_compare(sum(row['quantity'] for row in rows), self.quantity,
                             precision_rounding=self.product_uom_id.rounding):
                return None
            return trace
        except (ValueError, TypeError, KeyError):
            return None

    def _invoice_lot_trace_state(self):
        """Classify the stored value without writing anything.

        - known/unknown: a versioned snapshot that still validates.
        - invalid: a versioned snapshot that is corrupt or out of date.
        - absent/legacy: no versioned snapshot (a historical invoice line).
        """
        self.ensure_one()
        raw = self.cantidad_lote
        if not raw:
            return 'absent'
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            return 'invalid'
        if not isinstance(data, dict):
            return 'invalid'
        if data.get('schema') == 'thiemed.invoice.lots/1':
            trace = self._read_invoice_lot_trace()
            return trace['status'] if trace else 'invalid'
        return 'legacy'

    def _stock_invoice_lot_balances(self):
        """Delivered, linked-return-adjusted quantities in the invoice UoM."""
        balances = {}
        for sale_line in self.sale_line_ids:
            if sale_line.product_id != self.product_id:
                return None
            outgoing, incoming = sale_line._get_outgoing_incoming_moves()
            for sign, moves in ((1, outgoing), (-1, incoming)):
                for move in moves.filtered(lambda row: row.state == 'done'):
                    if sign < 0 and (
                        not move.origin_returned_move_id
                        or move.origin_returned_move_id.sale_line_id != sale_line
                        or move.origin_returned_move_id.state != 'done'
                    ):
                        return None
                    for stock_line in move.move_line_ids:
                        if stock_line.product_id != self.product_id:
                            return None
                        if not stock_line.quantity:
                            continue
                        if not stock_line.lot_id:
                            return None
                        if sign < 0 and stock_line.lot_id not in move.origin_returned_move_id.move_line_ids.lot_id:
                            return None
                        qty = stock_line.product_uom_id._compute_quantity(
                            stock_line.quantity, self.product_uom_id, round=False,
                        )
                        lot_id = stock_line.lot_id.id
                        balances[lot_id] = balances.get(lot_id, 0.0) + sign * qty
        return balances

    def _subtract_invoice_lot_history(self, balances, history, signed=True):
        """Unknown historical allocations cannot safely consume specific lots."""
        for line in history:
            trace = line._read_invoice_lot_trace()
            if not trace or trace['status'] != 'known':
                return False
            if set(line.sale_line_ids.ids) - set(self.sale_line_ids.ids):
                return False
            sign = -1 if signed and line.move_id.move_type == 'out_refund' else 1
            for row in trace['lots']:
                qty = line.product_uom_id._compute_quantity(
                    row['quantity'], self.product_uom_id, round=False,
                )
                lot_id = row['lot_id']
                balances[lot_id] = balances.get(lot_id, 0.0) - sign * qty
        return True

    def _credit_invoice_lot_balances(self):
        original = self.move_id.reversed_entry_id
        if not original or original.state == 'cancel':
            return None
        originals = original.invoice_line_ids.filtered(
            lambda row: row.product_id == self.product_id
            and set(row.sale_line_ids.ids) == set(self.sale_line_ids.ids)
        )
        if len(originals) != 1:
            return None
        trace = originals._read_invoice_lot_trace()
        if not trace or trace['status'] != 'known':
            return None
        balances = {
            row['lot_id']: originals.product_uom_id._compute_quantity(
                row['quantity'], self.product_uom_id, round=False,
            ) for row in trace['lots']
        }
        credits = self.env['account.move.line'].search([
            ('move_id.reversed_entry_id', '=', original.id),
            ('move_id.move_type', '=', 'out_refund'), ('move_id.state', '!=', 'cancel'),
            ('product_id', '=', self.product_id.id),
            ('sale_line_ids', 'in', self.sale_line_ids.ids),
        ]) - self
        return balances if self._subtract_invoice_lot_history(balances, credits, signed=False) else None

    def _prepare_invoice_lot_trace(self):
        self.ensure_one()
        trace = {
            'schema': 'thiemed.invoice.lots/1', 'status': 'unknown',
            'product_id': self.product_id.id, 'uom_id': self.product_uom_id.id,
            'move_type': self.move_id.move_type, 'quantity': self.quantity,
            'sale_line_ids': sorted(self.sale_line_ids.ids), 'lots': [],
            'reason': 'allocation_not_unambiguous',
        }
        if not self.sale_line_ids or self.quantity < 0:
            return trace
        if self.move_id.move_type == 'out_refund':
            balances = self._credit_invoice_lot_balances()
        else:
            balances = self._stock_invoice_lot_balances()
            history = self.sale_line_ids.invoice_lines.filtered(
                lambda row: row != self and row.product_id == self.product_id
                and row.move_id.state != 'cancel' and row.move_id.move_type in ('out_invoice', 'out_refund')
                and row.display_type == 'product' and not row.is_downpayment
            )
            if balances is not None and not self._subtract_invoice_lot_history(balances, history):
                trace['reason'] = 'unknown_prior_invoice_allocation'
                return trace
        if balances is None:
            return trace
        rounding = self.product_uom_id.rounding
        if any(float_compare(qty, 0, precision_rounding=rounding) < 0 for qty in balances.values()):
            trace['reason'] = 'stock_and_invoice_balances_differ'
            return trace
        balances = {lot: qty for lot, qty in balances.items() if not float_is_zero(qty, precision_rounding=rounding)}
        total = sum(balances.values())
        if float_is_zero(self.quantity, precision_rounding=rounding):
            allocations = {}
        elif len(balances) == 1 and float_compare(self.quantity, total, precision_rounding=rounding) <= 0:
            allocations = {next(iter(balances)): self.quantity}
        elif not float_compare(total, self.quantity, precision_rounding=rounding):
            allocations = balances
        else:
            return trace
        trace.update(status='known', reason='', lots=[
            {'lot_id': lot_id, 'quantity': qty} for lot_id, qty in sorted(allocations.items())
        ])
        return trace

    def _l10n_cl_get_line_amounts(self):
        self.ensure_one()
        res = super()._l10n_cl_get_line_amounts()

        res['line_description'] = (
            res.get('line_description')
            or self.name
            or (self.product_id.display_name or self.product_id.name or '')
        )

        res['main_currency'] = res.get('main_currency') or self.move_id.currency_id or self.company_currency_id

        if self.display_type in ('line_section', 'line_note'):
            res['price_item_document'] = res.get('price_item_document', 0.0) or 0.0
            res['price_line_document'] = res.get('price_line_document', 0.0) or 0.0
            res['total_discount'] = 0.0
            return res

        res['price_item_document'] = res.get('price_item_document', self.price_unit or 0.0) or 0.0
        res['price_line_document'] = res.get('price_line_document', self.price_subtotal or 0.0) or 0.0

        if self.discount:
            qty = self.quantity or 0.0
            base_sin_desc = (self.price_unit or 0.0) * qty
            disc = base_sin_desc * (self.discount / 100.0)
            cur = (self.move_id.currency_id or self.company_currency_id)
            res['total_discount'] = cur.round(disc) if cur else disc
        else:
            res['total_discount'] = 0.0

        return res

    # ---------- Helper seguro para precios de lista ----------
    def _safe_pricelist_price(self, pricelist, product, qty, partner, date_ctx):
        """Devuelve el precio de lista con fecha y compañía correctas.
        Si falta tasa de moneda o cualquier error, cae a price_unit o list_price.
        """
        self.ensure_one()
        fallback = self.price_unit or product.list_price or 0.0
        if not pricelist:
            return fallback
        try:
            pl = pricelist.with_company(self.company_id).with_context(date=str(date_ctx) if date_ctx else False)
            return pl._get_product_price(product, qty or 0.0, partner)
        except Exception as e:
            _logger.warning(
                "account_lot_expiration_reports: fallback de precio para producto %s (qty=%s). "
                "Motivo: %s", product.display_name, qty, e
            )
            return fallback

    def _unassigned_lot_lines(self, base):
        base = dict(base)
        base.update(nombre=_('Sin asignación inequívoca'), traceability_status='unknown')
        return {'unassigned': base}

    def _build_lot_rows(self, quantities, base, status):
        """Render ordered lot quantities; the last row absorbs rounding only."""
        rows = {}
        items = list(quantities.items())
        allocated = 0.0
        for index, (lot_id, quantity) in enumerate(items):
            lot = self.env['stock.lot'].browse(lot_id)
            qty = quantity if index < len(items) - 1 else self.quantity - allocated
            allocated += qty
            rows[str(lot.id)] = dict(
                base, cantidad=qty, nombre=lot.name,
                fecha_vencimiento=lot.expiration_date.strftime('%d/%m/%Y') if lot.expiration_date else '',
                traceability_status=status,
            )
        return rows or {'main': base}

    def _historical_lot_lines(self, base):
        """Read-only fallback for lines with no versioned snapshot.

        Only a fully consistent delivered-minus-linked-returns balance is used.
        Partial balances, negative balances or missing lots are not guessed.
        """
        self.ensure_one()
        if not self.sale_line_ids:
            return None
        balances = self._stock_invoice_lot_balances()
        if balances is None:
            return None
        rounding = self.product_uom_id.rounding
        if any(float_compare(qty, 0, precision_rounding=rounding) < 0 for qty in balances.values()):
            return None
        balances = {
            lot_id: qty for lot_id, qty in balances.items()
            if not float_is_zero(qty, precision_rounding=rounding)
        }
        if not balances or float_compare(sum(balances.values()), self.quantity, precision_rounding=rounding):
            return None
        return self._build_lot_rows(balances, base, 'historical')

    def _historical_kit_lot_lines(self, bom, base):
        """Preserve the old component/lot display only when it is exact.

        Each BOM component must net to ``bom_qty * invoice_quantity`` after
        linked returns. Proportional kit ratios are intentionally not used.
        """
        self.ensure_one()
        sale_lines = self.sale_line_ids
        if not sale_lines or not bom.bom_line_ids:
            return None
        order = sale_lines[:1].order_id
        pricelist = order.pricelist_id if order else False
        partner = order.partner_id if order else self.move_id.partner_id
        date_ctx = self.move_id.invoice_date or fields.Date.context_today(self)
        rows = {}
        for bom_line in bom.bom_line_ids:
            component = bom_line.product_id
            rounding = component.uom_id.rounding
            balances = {}
            for sale_line in sale_lines:
                done_moves = sale_line.move_ids.filtered(
                    lambda move: move.state == 'done' and move.product_id == component
                )
                for move in done_moves:
                    if move.origin_returned_move_id:
                        if not move.to_refund or move.origin_returned_move_id.state != 'done':
                            return None
                        sign = -1
                    else:
                        sign = 1
                    for stock_line in move.move_line_ids.filtered(
                        lambda line: line.product_id == component
                    ):
                        if not stock_line.quantity:
                            continue
                        if not stock_line.lot_id:
                            return None
                        qty = stock_line.product_uom_id._compute_quantity(
                            stock_line.quantity, component.uom_id, round=False,
                        )
                        lot_id = stock_line.lot_id.id
                        balances[lot_id] = balances.get(lot_id, 0.0) + sign * qty
            if not balances or any(
                float_compare(qty, 0, precision_rounding=rounding) < 0 for qty in balances.values()
            ):
                return None
            delivered_bom_uom = component.uom_id._compute_quantity(
                sum(balances.values()), bom_line.product_uom_id, round=False,
            )
            expected = bom_line.product_qty * self.quantity
            if float_compare(delivered_bom_uom, expected, precision_rounding=bom_line.product_uom_id.rounding):
                return None
            for lot_id, qty in balances.items():
                if float_is_zero(qty, precision_rounding=rounding):
                    continue
                lot = self.env['stock.lot'].browse(lot_id)
                rows['%s:%s' % (component.id, lot_id)] = {
                    'component_code': component.default_code or '',
                    'component_name': component.display_name or component.name or '',
                    'cantidad': qty, 'nombre': lot.name,
                    'fecha_vencimiento': lot.expiration_date.strftime('%d/%m/%Y') if lot.expiration_date else '',
                    'udm': component.uom_id.name,
                    'precio': self._safe_pricelist_price(pricelist, component, qty, partner, date_ctx),
                    'traceability_status': 'historical',
                }
        return rows or None

    def get_lote_lines(self):
        self.ensure_one()
        base = {
            'component_code': self.product_id.default_code or '',
            'component_name': self.product_id.display_name or self.product_id.name or '',
            'cantidad': self.quantity, 'nombre': '', 'fecha_vencimiento': '',
            'udm': self.product_uom_id.name, 'precio': self.price_unit,
        }
        if not self._is_invoice_lot_candidate():
            return {'main': base}
        bom = self._phantom_kit_bom()
        if bom:
            details = self._historical_kit_lot_lines(bom, base)
            return details or self._unassigned_lot_lines(base)
        state = self._invoice_lot_trace_state()
        if state == 'known':
            trace = self._read_invoice_lot_trace()
            quantities = {row['lot_id']: row['quantity'] for row in trace['lots']}
            return self._build_lot_rows(quantities, base, 'known')
        if state in ('unknown', 'invalid'):
            # New ambiguous snapshots and stale/corrupt snapshots are never
            # replaced by a historical guess.
            return self._unassigned_lot_lines(base)
        details = self._historical_lot_lines(base)
        return details or self._unassigned_lot_lines(base)

    def _get_invoice_lot_report_rows(self, line_amounts=None):
        """Return ordered lot rows with display amounts for the invoice report.

        Amounts are proportional to the lot quantity and preserve the line's
        displayed subtotal/discount by rounding the last row as a residual.
        This only affects report rendering; accounting/taxes/XML are untouched.
        """
        self.ensure_one()
        lotes = self.get_lote_lines()
        rows = []
        if line_amounts is None:
            line_amounts = self._l10n_cl_get_line_amounts()
        currency = line_amounts['main_currency']
        price_unit = line_amounts['price_item_document']
        line_subtotal = currency.round(line_amounts['price_line_document'])
        # The existing shared override returns total_discount in invoice currency.
        # Prepare the standard CL discount in main_currency ONLY for this report;
        # never change the shared values consumed by the DTE/XML pipeline.
        if self.discount != 100:
            line_discount = currency.round(
                line_amounts['price_subtotal'] / (1 - self.discount / 100) * self.discount / 100
            )
        else:
            rate = self.move_id.invoice_currency_rate or 1.0
            price_unit = self.price_unit / rate if currency != self.currency_id else self.price_unit
            line_discount = currency.round(price_unit * self.quantity)

        # Kit component quantities have different products/UoMs and cannot be
        # weights for the invoiced kit price. Preserve first-row-only amounts.
        distribute = (
            not self._phantom_kit_bom()
            and self.quantity > 0
            and all(row.get('traceability_status') in ('known', 'historical')
                    and row['cantidad'] >= 0 for row in lotes.values())
            and not float_compare(sum(row['cantidad'] for row in lotes.values()), self.quantity,
                                  precision_rounding=self.product_uom_id.rounding)
        )
        positive_keys = [key for key, row in lotes.items() if row['cantidad'] > 0]
        total_weight = sum(lotes[key]['cantidad'] for key in positive_keys)

        allocated_subtotal = 0.0
        allocated_discount = 0.0
        for index, (key, lv) in enumerate(lotes.items()):
            qty = lv['cantidad']
            if not distribute:
                subtotal = line_subtotal if index == 0 else 0.0
                discount = line_discount if index == 0 else 0.0
            elif not qty:
                subtotal = discount = 0.0
            elif key == positive_keys[-1]:
                subtotal = currency.round(line_subtotal - allocated_subtotal)
                discount = currency.round(line_discount - allocated_discount)
            else:
                ratio = qty / total_weight
                subtotal = currency.round(line_subtotal * ratio)
                discount = currency.round(line_discount * ratio)
                # Never consume more than the remaining amount (avoids sign flips).
                remaining_subtotal = currency.round(line_subtotal - allocated_subtotal)
                remaining_discount = currency.round(line_discount - allocated_discount)
                if line_subtotal >= 0:
                    subtotal = min(subtotal, remaining_subtotal)
                else:
                    subtotal = max(subtotal, remaining_subtotal)
                if line_discount >= 0:
                    discount = min(discount, remaining_discount)
                else:
                    discount = max(discount, remaining_discount)
            allocated_subtotal = currency.round(allocated_subtotal + subtotal)
            allocated_discount = currency.round(allocated_discount + discount)
            rows.append({
                'key': key,
                'lv': lv,
                'qty': qty,
                'price_unit': price_unit if distribute or index == 0 else 0.0,
                'discount_pct': self.discount if distribute or index == 0 else 0.0,
                'discount_amount': discount,
                'subtotal': subtotal,
                'currency': currency,
                'uom_name': lv.get('udm') or (self.product_uom_id and self.product_uom_id.name) or '',
                'lot_name': lv.get('nombre') or '',
                'expiry': lv.get('fecha_vencimiento') or '',
                'ref': lv.get('component_code') or (self.product_id.default_code or ''),
                'description': self.only_name(lv.get('component_name') or (self.name or self.product_id.display_name)),
            })
        return rows

    def only_name(self, name):
        if name and ']' in name:
            return name.split(']')[1]
        return name

    def only_code(self, name):
        if name and ']' in name:
            return name.split(']')[0].replace('[', '')
        return name

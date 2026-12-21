import json
from unittest.mock import patch

from odoo import Command, fields
from odoo.tests import TransactionCase, tagged
from odoo.tools import formatLang


@tagged('post_install', '-at_install')
class TestSaleInvoiceReturnLots(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.env.company
        cls.unit = cls.env.ref('uom.product_uom_unit')
        cls.box = cls.env['uom.uom'].create({
            'name': 'Invoice lot test box (2)', 'relative_uom_id': cls.unit.id,
            'relative_factor': 2,
        })
        cls.tax = cls.env['account.tax'].search([
            ('company_id', '=', cls.company.id), ('type_tax_use', '=', 'sale'),
            ('amount', '=', 19),
        ], limit=1)
        if not cls.tax:
            raise AssertionError('The isolated test company requires a 19% sales tax')
        cls.partner = cls.env['res.partner'].create({
            'name': 'Synthetic invoice lot customer',
            'country_id': cls.env.ref('base.cl').id,
            'l10n_cl_delivery_guide_price': 'none',
        })
        cls.product = cls.env['product.product'].create({
            'name': 'Synthetic return lot product', 'is_storable': True,
            'tracking': 'lot', 'invoice_policy': 'delivery',
            'uom_id': cls.unit.id, 'taxes_id': [Command.set(cls.tax.ids)],
        })
        cls.lot_a = cls.env['stock.lot'].create({'name': '250519', 'product_id': cls.product.id})
        cls.lot_b = cls.env['stock.lot'].create({'name': '250520', 'product_id': cls.product.id})
        cls.pricelist = cls.env['product.pricelist'].create({
            'name': 'Invoice lot CLP', 'currency_id': cls.company.currency_id.id,
            'company_id': cls.company.id,
        })
        # An isolated, non-electronic journal: posting tests must never emit DTE.
        cls.journal = cls.env['account.journal'].create({
            'name': 'Synthetic lot invoices', 'code': 'LTSY', 'type': 'sale',
            'company_id': cls.company.id, 'l10n_latam_use_documents': False,
        })

    def setUp(self):
        super().setUp()
        for model in ('account.move', 'stock.picking'):
            for name in ('_l10n_cl_create_dte', '_l10n_cl_send_dte_to_sii'):
                if hasattr(type(self.env[model]), name):
                    self.startPatcher(patch.object(
                        type(self.env[model]), name, side_effect=AssertionError('DTE forbidden in lot tests'),
                    ))

    def _sale(self, specs=None, ordered=5, discount=0):
        specs = specs or [(self.lot_a, 1, self.unit), (self.lot_b, 4, self.unit)]
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id, 'pricelist_id': self.pricelist.id,
            'order_line': [Command.create({
                'product_id': self.product.id, 'product_uom_qty': ordered,
                'price_unit': 100, 'discount': discount, 'tax_ids': [Command.set(self.tax.ids)],
            })],
        })
        with patch.object(type(self.env['base.automation']), '_process', return_value=True):
            order.with_context(send_email=False).action_confirm()
        line = order.order_line.filtered(lambda row: row.product_id == self.product)
        move = order.picking_ids.move_ids.filtered(lambda row: row.product_id == self.product)
        self.assertEqual(len(move), 1)
        self.assertFalse(move.move_line_ids)
        for lot, quantity, uom in specs:
            self.env['stock.move.line'].create({
                'move_id': move.id, 'picking_id': move.picking_id.id,
                'product_id': self.product.id, 'product_uom_id': uom.id,
                'quantity': quantity, 'picked': True, 'lot_id': lot.id,
                'location_id': move.location_id.id, 'location_dest_id': move.location_dest_id.id,
            })
        move.picking_id.with_context(skip_backorder=True).button_validate()
        self.assertEqual(move.state, 'done')
        return line, move

    def _return(self, move, lot, quantity=1, done=True):
        wizard = self.env['stock.return.picking'].with_context(
            active_model='stock.picking', active_id=move.picking_id.id,
            active_ids=move.picking_id.ids,
        ).create({'picking_id': move.picking_id.id})
        wizard.product_return_moves.write({'quantity': quantity})
        action = wizard.action_create_returns()
        picking = self.env['stock.picking'].browse(action['res_id'])
        returned = picking.move_ids.filtered(lambda row: row.product_id == self.product)
        returned.to_refund = True
        self.assertLessEqual(len(returned.move_line_ids), 1)
        if returned.move_line_ids:
            returned.move_line_ids.write({'lot_id': lot.id, 'quantity': quantity, 'picked': True})
        else:
            self.env['stock.move.line'].create({
                'move_id': returned.id, 'picking_id': picking.id,
                'product_id': self.product.id, 'product_uom_id': returned.product_uom.id,
                'quantity': quantity, 'picked': True, 'lot_id': lot.id,
                'location_id': returned.location_id.id, 'location_dest_id': returned.location_dest_id.id,
            })
        if done:
            picking.with_context(skip_backorder=True).button_validate()
            self.assertEqual(picking.state, 'done')
        return returned

    def _invoice(self, line, quantity=None, kind='out_invoice', original=None, **optional):
        if quantity is not None:
            optional['quantity'] = quantity
        vals = {
            'move_type': kind, 'partner_id': self.partner.id, 'journal_id': self.journal.id,
            'invoice_date': fields.Date.today(),
            'invoice_line_ids': [Command.create(line._prepare_invoice_line(**optional))],
        }
        if original:
            vals['reversed_entry_id'] = original.id
        invoice = self.env['account.move'].create(vals)
        self.assertFalse(invoice.l10n_latam_use_documents)
        return invoice, invoice.invoice_line_ids.filtered(lambda row: row.product_id == self.product)

    def _lots(self, line):
        rows = line.get_lote_lines()
        self.assertAlmostEqual(sum(row['cantidad'] for row in rows.values()), line.quantity)
        return {row['nombre']: row['cantidad'] for row in rows.values()}

    def _assert_unknown(self, line):
        rows = line.get_lote_lines()
        self.assertEqual(len(rows), 1)
        self.assertEqual(next(iter(rows.values()))['traceability_status'], 'unknown')
        self.assertAlmostEqual(sum(row['cantidad'] for row in rows.values()), line.quantity)

    def test_so39912_standard_quantity_and_second_lot_return(self):
        line, move = self._sale()
        self._return(move, self.lot_b)
        self.assertEqual(line.qty_delivered, 4)
        self.assertEqual(line._prepare_invoice_line()['quantity'], 4)
        invoice = line.order_id.with_context(default_journal_id=self.journal.id)._create_invoices()
        item = invoice.invoice_line_ids.filtered(lambda row: row.product_id == self.product)
        self.assertEqual(item.quantity, 4)
        self.assertEqual(self._lots(item), {'250519': 1, '250520': 3})
        self.assertEqual(line.qty_to_invoice, 0)

    def test_first_lot_return_has_no_first_lot_allocation(self):
        line, move = self._sale()
        self._return(move, self.lot_a)
        _invoice, item = self._invoice(line)
        self.assertEqual(item.quantity, 4)
        self.assertEqual(self._lots(item), {'250520': 4})

    def test_partial_multilot_draft_is_explicitly_ambiguous(self):
        line, move = self._sale()
        self._return(move, self.lot_b)
        _first, item = self._invoice(line, 1)
        self.assertEqual(line.qty_invoiced, 1)
        self.assertEqual(line.qty_to_invoice, 3)
        self.assertEqual(line._prepare_invoice_line()['quantity'], 3)
        self._assert_unknown(item)
        _second, remaining = self._invoice(line)
        self.assertEqual(remaining.quantity, 3)
        self._assert_unknown(remaining)

    def test_successive_single_lot_partials_are_unambiguous(self):
        line, _move = self._sale([(self.lot_b, 4, self.unit)], ordered=4)
        _first, one = self._invoice(line, 1)
        _second, three = self._invoice(line)
        self.assertEqual(self._lots(one), {'250520': 1})
        self.assertEqual(self._lots(three), {'250520': 3})
        self.assertEqual(line.qty_to_invoice, 0)

    def test_cancelled_draft_does_not_reserve_lots(self):
        line, move = self._sale()
        self._return(move, self.lot_b)
        first, old = self._invoice(line)
        original = old.cantidad_lote
        first.button_cancel()
        self.assertEqual(line.qty_to_invoice, 4)
        _second, item = self._invoice(line)
        self.assertEqual(self._lots(item), {'250519': 1, '250520': 3})
        self.assertEqual(old.cantidad_lote, original)

    def test_posting_partial_and_is_factured_do_not_change_allocation(self):
        line, move = self._sale([(self.lot_b, 4, self.unit)], ordered=4)
        first, one = self._invoice(line, 1)
        snapshot = one.cantidad_lote
        first.action_post()
        self.assertEqual(first.state, 'posted')
        self.assertTrue(all(move.move_line_ids.mapped('is_factured')))
        _second, three = self._invoice(line)
        self.assertEqual(three.quantity, 3)
        self.assertEqual(self._lots(three), {'250520': 3})
        self.assertEqual(one.cantidad_lote, snapshot)

    def test_full_credit_copies_proven_original_lots(self):
        line, move = self._sale()
        self._return(move, self.lot_b)
        original, item = self._invoice(line)
        original.action_post()
        credit = original._reverse_moves(default_values_list=[{'invoice_date': fields.Date.today()}])
        refund = credit.invoice_line_ids.filtered(lambda row: row.product_id == self.product)
        self.assertEqual(credit.move_type, 'out_refund')
        self.assertEqual(self._lots(refund), self._lots(item))
        self.assertEqual(json.loads(refund.cantidad_lote)['move_type'], 'out_refund')

    def test_partial_single_lot_credit_and_reinvoice(self):
        line, _move = self._sale([(self.lot_b, 4, self.unit)], ordered=4)
        original, _item = self._invoice(line)
        original.action_post()
        credit, refund = self._invoice(line, 1, kind='out_refund', original=original)
        self.assertEqual(self._lots(refund), {'250520': 1})
        credit.action_post()
        self.assertEqual(line.qty_to_invoice, 1)
        _new, replacement = self._invoice(line)
        self.assertEqual(self._lots(replacement), {'250520': 1})

    def test_partial_multilot_credit_does_not_guess_returned_lot(self):
        line, _move = self._sale()
        original, _item = self._invoice(line)
        _credit, refund = self._invoice(line, 1, kind='out_refund', original=original)
        self._assert_unknown(refund)

    def test_credit_without_original_link_is_unknown(self):
        line, _move = self._sale([(self.lot_b, 4, self.unit)], ordered=4)
        self._invoice(line)
        _credit, refund = self._invoice(line, 1, kind='out_refund')
        self._assert_unknown(refund)

    def test_pending_and_cancelled_return_do_not_reduce_lots(self):
        line, move = self._sale()
        returned = self._return(move, self.lot_b, done=False)
        self.assertEqual(line.qty_delivered, 5)
        returned.picking_id.action_cancel()
        _invoice, item = self._invoice(line)
        self.assertEqual(self._lots(item), {'250519': 1, '250520': 4})

    def test_new_return_does_not_rewrite_old_invoice_snapshot(self):
        line, move = self._sale()
        _invoice, item = self._invoice(line)
        snapshot = item.cantidad_lote
        self._return(move, self.lot_a)
        self.assertEqual(item.cantidad_lote, snapshot)
        self.assertEqual(self._lots(item), {'250519': 1, '250520': 4})

    def test_mixed_stock_uom_and_invoice_uom(self):
        line, move = self._sale([
            (self.lot_a, 1, self.box), (self.lot_b, 1, self.unit),
        ], ordered=3)
        self._return(move, self.lot_a)
        _invoice, item = self._invoice(line, 1, product_uom_id=self.box.id, price_unit=200)
        self.assertEqual(self._lots(item), {'250519': 0.5, '250520': 0.5})
        self.assertEqual(line.qty_invoiced, 2)

    def test_fractional_deliveries_and_return(self):
        line, move = self._sale([
            (self.lot_a, 1.25, self.unit), (self.lot_b, 0.75, self.unit),
        ], ordered=2)
        self._return(move, self.lot_a, 0.25)
        _invoice, item = self._invoice(line)
        self.assertEqual(item.quantity, 1.75)
        self.assertEqual(self._lots(item), {'250519': 1, '250520': 0.75})

    def test_optional_values_prices_discounts_and_taxes(self):
        line, move = self._sale(discount=10)
        self._return(move, self.lot_b)
        prepared = line._prepare_invoice_line(quantity=2, price_unit=250, discount=5, name='Custom fixture')
        self.assertEqual((prepared['quantity'], prepared['price_unit'], prepared['discount']), (2, 250, 5))
        self.assertEqual(prepared['name'], 'Custom fixture')
        _invoice, item = self._invoice(line)
        self.assertEqual((item.quantity, item.price_unit, item.discount), (4, 100, 10))
        self.assertEqual(item.price_subtotal, 360)
        self.assertEqual(item.price_total, 428)
        self.assertEqual(item.tax_ids, self.tax)

    def test_legacy_json_is_not_an_invoice_lot_association(self):
        line, _move = self._sale()
        _invoice, item = self._invoice(line, 1)
        legacy = json.dumps({'250519': 1, '250520': 4})
        item.cantidad_lote = legacy
        self._assert_unknown(item)
        self.assertEqual(item.cantidad_lote, legacy)

    def test_editing_quantity_does_not_scale_old_lots_arbitrarily(self):
        line, move = self._sale()
        self._return(move, self.lot_b)
        _invoice, item = self._invoice(line)
        original = item.cantidad_lote
        item.quantity = 1
        self._assert_unknown(item)
        self.assertEqual(item.cantidad_lote, original)

    def test_negative_and_zero_invoice_quantities_keep_visual_sum(self):
        line, _move = self._sale()
        _invoice, negative = self._invoice(line, -1)
        self._assert_unknown(negative)
        _zero_invoice, zero = self._invoice(line, 0)
        self.assertEqual(sum(row['cantidad'] for row in zero.get_lote_lines().values()), 0)

    def test_legacy_flags_do_not_override_standard_quantity(self):
        line, move = self._sale()
        returned = self._return(move, self.lot_b)
        (move | returned).move_line_ids.write({'is_factured': True})
        self.assertEqual(line._prepare_invoice_line()['quantity'], 4)
        _invoice, item = self._invoice(line)
        self.assertEqual(self._lots(item), {'250519': 1, '250520': 3})

    def test_unlinked_return_is_not_assigned_to_a_lot(self):
        line, move = self._sale()
        returned = self._return(move, self.lot_b)
        returned.origin_returned_move_id = False
        _invoice, item = self._invoice(line)
        self._assert_unknown(item)

    def test_malformed_trace_does_not_break_report(self):
        line, _move = self._sale()
        _invoice, item = self._invoice(line)
        item.cantidad_lote = 'not JSON'
        self._assert_unknown(item)

    def test_pending_return_is_not_deducted_before_validation(self):
        line, move = self._sale()
        self._return(move, self.lot_b, done=False)
        _invoice, item = self._invoice(line)
        self.assertEqual(item.quantity, 5)
        self.assertEqual(self._lots(item), {'250519': 1, '250520': 4})

    def test_reversed_move_line_order_does_not_choose_lots(self):
        line, move = self._sale([
            (self.lot_b, 4, self.unit), (self.lot_a, 1, self.unit),
        ])
        self._return(move, self.lot_b)
        _invoice, item = self._invoice(line)
        self.assertEqual(self._lots(item), {'250519': 1, '250520': 3})

    def test_cancelled_credit_does_not_release_lot_capacity(self):
        line, _move = self._sale([(self.lot_b, 4, self.unit)], ordered=4)
        original, _item = self._invoice(line)
        original.action_post()
        credit, _refund = self._invoice(line, 1, kind='out_refund', original=original)
        self.assertEqual(line.qty_to_invoice, 1)
        credit.button_cancel()
        self.assertEqual(line.qty_to_invoice, 0)
        _extra_invoice, extra = self._invoice(line, 1)
        self._assert_unknown(extra)

    def test_snapshot_cannot_be_reused_by_copying_an_invoice(self):
        line, move = self._sale()
        self._return(move, self.lot_b)
        original, item = self._invoice(line)
        copied = original.copy()
        copied_item = copied.invoice_line_ids.filtered(lambda row: row.product_id == self.product)
        self._assert_unknown(copied_item)
        self.assertEqual(self._lots(item), {'250519': 1, '250520': 3})

    def test_invoice_html_has_unknown_label_and_fractional_lot_quantity(self):
        self.partner.lang = 'en_US'
        line, _move = self._sale()
        ambiguous, _item = self._invoice(line, 1)
        report = self.env.ref('account.account_invoices')
        with patch.object(type(ambiguous), '_get_name_invoice_report', return_value='l10n_cl.report_invoice_document'):
            content, _format = report._render_qweb_html(report.report_name, ambiguous.ids)
        self.assertIn('Sin asignación inequívoca', content.decode())

        fractional_line, _move = self._sale([
            (self.lot_a, 1, self.unit), (self.lot_b, 0.75, self.unit),
        ], ordered=1.75)
        fractional, item = self._invoice(fractional_line)
        self.assertEqual(self._lots(item), {'250519': 1, '250520': 0.75})
        with patch.object(type(fractional), '_get_name_invoice_report', return_value='l10n_cl.report_invoice_document'):
            content, _format = report._render_qweb_html(report.report_name, fractional.ids)
        from lxml import html
        tree = html.fromstring(content)
        quantities = [
            ' '.join(cell.itertext())
            for cell in tree.xpath('//tr[td[normalize-space(.)="250520"]]/td[3]')
        ]
        self.assertTrue(any('0.75' in value for value in quantities), quantities)

    def _historical(self, item):
        item.cantidad_lote = False
        self.assertEqual(item._invoice_lot_trace_state(), 'absent')

    def test_historical_full_invoice_keeps_verifiable_lots(self):
        line, _move = self._sale()
        _invoice, item = self._invoice(line)
        self.assertEqual(item._invoice_lot_trace_state(), 'known')
        self._historical(item)
        details = item.get_lote_lines()
        self.assertEqual(
            {row['nombre']: row['cantidad'] for row in details.values()},
            {'250519': 1, '250520': 4},
        )
        self.assertTrue(all(row['traceability_status'] == 'historical' for row in details.values()))

    def test_historical_partial_multilot_is_unambiguous_only_if_exact(self):
        line, _move = self._sale()
        _invoice, item = self._invoice(line, 2)
        self._historical(item)
        self._assert_unknown(item)

    def test_historical_invoice_with_return_keeps_net_lots(self):
        line, move = self._sale()
        self._return(move, self.lot_b)
        _invoice, item = self._invoice(line)
        self.assertEqual(item.quantity, 4)
        self._historical(item)
        self.assertEqual(self._lots(item), {'250519': 1, '250520': 3})

    def test_historical_return_after_invoice_is_not_silently_trimmed(self):
        line, move = self._sale()
        _invoice, item = self._invoice(line)
        self._historical(item)
        self._return(move, self.lot_b)
        self._assert_unknown(item)

    def test_historical_without_sale_lines_is_unknown(self):
        invoice = self.env['account.move'].create({
            'move_type': 'out_invoice', 'partner_id': self.partner.id,
            'journal_id': self.journal.id, 'invoice_date': fields.Date.today(),
            'invoice_line_ids': [Command.create({
                'product_id': self.product.id, 'quantity': 2, 'product_uom_id': self.unit.id,
                'price_unit': 100, 'tax_ids': [Command.set(self.tax.ids)],
            })],
        })
        item = invoice.invoice_line_ids
        self.assertFalse(item.sale_line_ids)
        self._historical(item)
        self._assert_unknown(item)

    def test_new_known_snapshot_is_not_replaced_by_stock_changes(self):
        line, move = self._sale([(self.lot_b, 4, self.unit)], ordered=4)
        _invoice, item = self._invoice(line)
        snapshot = item.cantidad_lote
        self.assertEqual(item._invoice_lot_trace_state(), 'known')
        self._return(move, self.lot_b)
        self.assertEqual(item._invoice_lot_trace_state(), 'known')
        self.assertEqual(self._lots(item), {'250520': 4})
        self.assertEqual(item.cantidad_lote, snapshot)

    def test_new_unknown_snapshot_never_falls_back(self):
        line, _move = self._sale()
        _invoice, item = self._invoice(line, 1)
        self.assertEqual(item._invoice_lot_trace_state(), 'unknown')
        self._assert_unknown(item)

    def test_invalid_snapshot_never_falls_back(self):
        line, _move = self._sale()
        _invoice, item = self._invoice(line)
        item.quantity = 1
        self.assertEqual(item._invoice_lot_trace_state(), 'invalid')
        self._assert_unknown(item)

    def test_reprinting_historical_invoice_does_not_write(self):
        line, move = self._sale()
        _invoice, item = self._invoice(line)
        self._historical(item)
        before_lote = item.cantidad_lote
        before_write = item.write_date
        report = self.env.ref('account.account_invoices')
        with patch.object(type(item.move_id), '_get_name_invoice_report', return_value='l10n_cl.report_invoice_document'):
            report._render_qweb_html(report.report_name, item.move_id.ids)
        self.assertEqual(item.cantidad_lote, before_lote)
        self.assertEqual(item.write_date, before_write)
        self.assertEqual(self._lots(item), {'250519': 1, '250520': 4})

    def _kit_fixture(self):
        component_a = self.env['product.product'].create({
            'name': 'Synthetic kit component A', 'is_storable': True, 'tracking': 'lot',
            'uom_id': self.unit.id, 'invoice_policy': 'delivery',
        })
        component_b = self.env['product.product'].create({
            'name': 'Synthetic kit component B', 'is_storable': True, 'tracking': 'lot',
            'uom_id': self.unit.id, 'invoice_policy': 'delivery',
        })
        kit = self.env['product.product'].create({
            'name': 'Synthetic phantom kit', 'is_storable': True, 'tracking': 'none',
            'uom_id': self.unit.id, 'invoice_policy': 'delivery',
            'taxes_id': [Command.set(self.tax.ids)],
        })
        self.env['mrp.bom'].create({
            'product_tmpl_id': kit.product_tmpl_id.id, 'product_qty': 1,
            'product_uom_id': self.unit.id, 'type': 'phantom',
            'bom_line_ids': [
                Command.create({'product_id': component_a.id, 'product_qty': 1, 'product_uom_id': self.unit.id}),
                Command.create({'product_id': component_b.id, 'product_qty': 2, 'product_uom_id': self.unit.id}),
            ],
        })
        lot_a1 = self.env['stock.lot'].create({'name': 'KIT-A-1', 'product_id': component_a.id})
        lot_a2 = self.env['stock.lot'].create({'name': 'KIT-A-2', 'product_id': component_a.id})
        lot_b1 = self.env['stock.lot'].create({'name': 'KIT-B-1', 'product_id': component_b.id})
        return kit, component_a, component_b, lot_a1, lot_a2, lot_b1

    def _deliver_kit(self, kit, component_a, component_b, lot_a1, lot_a2, lot_b1):
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id, 'pricelist_id': self.pricelist.id,
            'order_line': [Command.create({
                'product_id': kit.id, 'product_uom_qty': 3,
                'price_unit': 100, 'tax_ids': [Command.set(self.tax.ids)],
            })],
        })
        with patch.object(type(self.env['base.automation']), '_process', return_value=True):
            order.with_context(send_email=False).action_confirm()
        moves = order.picking_ids.move_ids
        move_a = moves.filtered(lambda move: move.product_id == component_a)
        move_b = moves.filtered(lambda move: move.product_id == component_b)
        self.assertEqual((move_a.product_uom_qty, move_b.product_uom_qty), (3, 6))
        for move, specs in ((move_a, [(lot_a1, 2), (lot_a2, 1)]), (move_b, [(lot_b1, 6)])):
            for lot, quantity in specs:
                self.env['stock.move.line'].create({
                    'move_id': move.id, 'picking_id': move.picking_id.id,
                    'product_id': move.product_id.id, 'product_uom_id': self.unit.id,
                    'quantity': quantity, 'picked': True, 'lot_id': lot.id,
                    'location_id': move.location_id.id, 'location_dest_id': move.location_dest_id.id,
                })
        order.picking_ids.with_context(skip_backorder=True).button_validate()
        return order

    def _render_invoice_html(self, invoice):
        self.partner.lang = 'en_US'
        report = self.env.ref('account.account_invoices')
        with patch.object(
            type(invoice), '_get_name_invoice_report',
            return_value='l10n_cl.report_invoice_document',
        ):
            content, _format = report._render_qweb_html(report.report_name, invoice.ids)
        return content.decode()

    def _assert_report_lot_cells(self, invoice, expected, currency):
        from lxml import html
        tree = html.fromstring(self._render_invoice_html(invoice))
        for lot_name, amounts in expected.items():
            rendered = tree.xpath('//tr[td[4][normalize-space(.)="%s"]]' % lot_name)
            self.assertTrue(rendered, lot_name)
            for row in rendered:
                cells = row.xpath('./td')
                for column, amount in amounts.items():
                    actual = ' '.join(' '.join(cells[column].itertext()).split())
                    formatted = ' '.join(formatLang(self.env, amount, currency_obj=currency).split())
                    self.assertEqual(actual, formatted, (lot_name, column))

    def test_report_distributes_amounts_per_lot_and_keeps_accounting(self):
        line, _move = self._sale(discount=10)
        invoice, item = self._invoice(line)
        rows = item._get_invoice_lot_report_rows()
        self.assertEqual([row['qty'] for row in rows], [1.0, 4.0])
        self.assertEqual([row['price_unit'] for row in rows], [100.0, 100.0])
        self.assertEqual([row['discount_pct'] for row in rows], [10.0, 10.0])
        self.assertEqual([row['discount_amount'] for row in rows], [10.0, 40.0])
        self.assertEqual([row['subtotal'] for row in rows], [90.0, 360.0])
        self.assertEqual(sum(row['subtotal'] for row in rows), item.price_subtotal)
        # Accounting/taxes unchanged by report rendering data.
        before = (item.price_unit, item.discount, item.price_subtotal, item.price_total,
                  invoice.amount_untaxed, invoice.amount_tax, invoice.amount_total, item.debit, item.credit)
        item._get_invoice_lot_report_rows()
        after = (item.price_unit, item.discount, item.price_subtotal, item.price_total,
                 invoice.amount_untaxed, invoice.amount_tax, invoice.amount_total, item.debit, item.credit)
        self.assertEqual(before, after)

        self._assert_report_lot_cells(invoice, {
            self.lot_a.name: {5: 100, 7: 10, 8: 90},
            self.lot_b.name: {5: 100, 7: 40, 8: 360},
        }, self.company.currency_id)

    def test_report_rounding_residual_keeps_exact_subtotal(self):
        lot_c = self.env['stock.lot'].create({'name': '250521', 'product_id': self.product.id})
        line, _move = self._sale([
            (self.lot_a, 1, self.unit), (self.lot_b, 1, self.unit), (lot_c, 1, self.unit),
        ], ordered=3)
        _invoice, item = self._invoice(line, price_unit=100 / 3)
        for sign in (1, -1):
            item.price_unit = sign * 100 / 3
            rows = item._get_invoice_lot_report_rows()
            self.assertEqual([row['subtotal'] for row in rows], [sign * 33, sign * 33, sign * 34])
            self.assertEqual(sum(row['subtotal'] for row in rows), item.price_subtotal)

    def test_report_small_amounts_and_zero_lot_do_not_reverse_sign(self):
        line, _move = self._sale(ordered=5)
        _invoice, item = self._invoice(line, price_unit=0.4)
        # Exercise several half-peso shares and a trailing zero snapshot row.
        lotes = {str(i): {'cantidad': qty, 'traceability_status': 'known'}
                 for i, qty in enumerate([1.25, 1.25, 1.25, 1.25, 0])}
        with patch.object(type(item), 'get_lote_lines', return_value=lotes):
            for sign in (1, -1):
                item.price_unit = sign * 0.4
                rows = item._get_invoice_lot_report_rows()
                self.assertEqual(sum(row['subtotal'] for row in rows), sign * 2)
                self.assertTrue(all(row['subtotal'] * sign >= 0 for row in rows))
                self.assertEqual(rows[-1]['subtotal'], 0)

    def test_report_domestic_and_export_use_main_currency(self):
        usd = self.env.ref('base.USD')
        usd.active = True
        self.env['res.currency.rate'].create({
            'name': fields.Date.today(),
            'currency_id': usd.id,
            'rate': 0.001,
            'company_id': self.company.root_id.id,
        })
        self.pricelist.currency_id = usd
        line, _move = self._sale(discount=10)
        invoice, item = self._invoice(line, price_unit=10)
        invoice.currency_id = usd
        self.assertEqual(invoice.currency_id, usd)
        before = item._l10n_cl_get_line_amounts()
        rows = item._get_invoice_lot_report_rows(before)
        self.assertTrue(all(row['currency'] == self.company.currency_id for row in rows))
        self.assertEqual([row['price_unit'] for row in rows], [10000, 10000])
        self.assertEqual([row['subtotal'] for row in rows], [9000, 36000])
        self.assertEqual([row['discount_amount'] for row in rows], [1000, 4000])
        self.assertEqual(sum(row['subtotal'] for row in rows), before['price_line_document'])
        self._assert_report_lot_cells(invoice, {
            self.lot_a.name: {5: 10000, 7: 1000, 8: 9000},
            self.lot_b.name: {5: 10000, 7: 4000, 8: 36000},
        }, self.company.currency_id)
        self.assertEqual(item._l10n_cl_get_line_amounts(), before)

        # An export document uses invoice currency, including its cents.
        export_type = self.env['l10n_latam.document.type'].search([
            ('code', '=', '110'), ('country_id.code', '=', 'CL'),
        ], limit=1)
        self.assertTrue(export_type)
        invoice.l10n_latam_document_type_id = export_type
        item.write({'tax_ids': [Command.clear()], 'price_unit': 10.01})
        amounts = item._l10n_cl_get_line_amounts()
        rows = item._get_invoice_lot_report_rows(amounts)
        self.assertTrue(all(row['currency'] == usd for row in rows))
        self.assertEqual(sum(row['subtotal'] for row in rows), amounts['price_line_document'])
        self.assertEqual([row['subtotal'] for row in rows], [9.01, 36.04])
        self._assert_report_lot_cells(invoice, {
            self.lot_a.name: {5: amounts['price_item_document'], 7: 1, 8: 9.01},
            self.lot_b.name: {5: amounts['price_item_document'], 7: 4.01, 8: 36.04},
        }, usd)

    def test_report_historical_and_refund_amounts_are_distributed(self):
        line, _move = self._sale()
        original, item = self._invoice(line)
        original.action_post()
        self._historical(item)
        rows = item._get_invoice_lot_report_rows()
        self.assertEqual(sum(row['subtotal'] for row in rows), item.price_subtotal)
        self.assertEqual([row['qty'] for row in rows], [1.0, 4.0])
        self.assertEqual([row['subtotal'] for row in rows], [100.0, 400.0])

        credit = original._reverse_moves(default_values_list=[{'invoice_date': fields.Date.today()}])
        refund = credit.invoice_line_ids.filtered(lambda row: row.product_id == self.product)
        refund_rows = refund._get_invoice_lot_report_rows()
        self.assertEqual(sum(row['subtotal'] for row in refund_rows), refund.price_subtotal)
        self.assertTrue(all(row['currency'] == refund.currency_id for row in refund_rows))

    def test_report_eur_and_uf_domestic_invoices_use_booked_rate(self):
        for name, rate in (('EUR', 0.001), ('UF', 0.000025)):
            with self.subTest(currency=name):
                currency = self.env['res.currency'].with_context(active_test=False).search([
                    ('name', '=', name),
                ], limit=1)
                self.assertTrue(currency)
                currency.active = True
                self.env['res.currency.rate'].create({
                    'name': fields.Date.today(), 'currency_id': currency.id,
                    'rate': rate, 'company_id': self.company.root_id.id,
                })
                line, _move = self._sale(discount=10)
                invoice, item = self._invoice(line, price_unit=10)
                invoice.currency_id = currency
                amounts = item._l10n_cl_get_line_amounts()
                rows = item._get_invoice_lot_report_rows(amounts)
                self.assertTrue(all(row['currency'] == self.company.currency_id for row in rows))
                self.assertEqual(sum(row['subtotal'] for row in rows), amounts['price_line_document'])
                self.assertEqual(rows[0]['subtotal'], 9 / rate)
                self.assertEqual(rows[1]['subtotal'], 36 / rate)
                self.assertEqual([row['discount_amount'] for row in rows], [1 / rate, 4 / rate])

    def test_report_tax_included_preserves_localized_subtotal(self):
        tax = self.tax.copy({'price_include_override': 'tax_included'})
        line, _move = self._sale(discount=10)
        invoice, item = self._invoice(line, price_unit=119, tax_ids=[Command.set(tax.ids)])
        amounts = item._l10n_cl_get_line_amounts()
        self.assertEqual(item.price_subtotal, 450)
        self.assertEqual(amounts['price_line_document'], 450)
        rows = item._get_invoice_lot_report_rows(amounts)
        self.assertEqual([row['price_unit'] for row in rows], [100, 100])
        self.assertEqual([row['subtotal'] for row in rows], [90, 360])
        self.assertEqual([row['discount_amount'] for row in rows], [10, 40])
        self._assert_report_lot_cells(invoice, {
            self.lot_a.name: {5: 100, 7: 10, 8: 90},
            self.lot_b.name: {5: 100, 7: 40, 8: 360},
        }, self.company.currency_id)
        self.assertEqual(item._l10n_cl_get_line_amounts(), amounts)

    def test_report_unknown_negative_zero_and_full_discount(self):
        line, _move = self._sale()
        for quantity in (1, -1, 0):
            _invoice, item = self._invoice(line, quantity)
            before = item._l10n_cl_get_line_amounts()
            rows = item._get_invoice_lot_report_rows(before)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]['subtotal'], before['price_line_document'])
        _invoice, item = self._invoice(line, 5, discount=100)
        rows = item._get_invoice_lot_report_rows()
        self.assertTrue(all(row['subtotal'] == 0 for row in rows))
        self.assertEqual(sum(row['discount_amount'] for row in rows), 500)
        self.assertEqual(rows[0]['price_unit'], 100)

    def test_report_fractional_uom_return_credit_and_reprint(self):
        line, move = self._sale([
            (self.lot_a, 1, self.box), (self.lot_b, 1, self.unit),
        ], ordered=3, discount=10)
        self._return(move, self.lot_a)
        invoice, item = self._invoice(line, 1, product_uom_id=self.box.id, price_unit=200)
        amounts_before = item._l10n_cl_get_line_amounts()
        total_before = invoice.amount_total
        self.assertEqual([row['subtotal'] for row in item._get_invoice_lot_report_rows()], [90, 90])
        # Numeric synthetic header for the CL report; the journal deliberately
        # remains non-electronic, so posting cannot generate a DTE.
        invoice.name = '123'
        invoice.action_post()
        credit = invoice._reverse_moves(default_values_list=[{'invoice_date': fields.Date.today()}])
        refund = credit.invoice_line_ids.filtered(lambda row: row.product_id == self.product)
        self.assertEqual([row['subtotal'] for row in refund._get_invoice_lot_report_rows()], [90, 90])
        self._historical(item)
        stored = (item.cantidad_lote, item.write_date)
        stock_before = move.move_line_ids.read(['quantity', 'lot_id', 'write_date'])
        self._assert_report_lot_cells(invoice, {
            self.lot_a.name: {5: 200, 7: 10, 8: 90},
            self.lot_b.name: {5: 200, 7: 10, 8: 90},
        }, self.company.currency_id)
        self.assertEqual((item.cantidad_lote, item.write_date), stored)
        self.assertEqual(item._l10n_cl_get_line_amounts(), amounts_before)
        self.assertEqual(invoice.amount_total, total_before)
        self.assertEqual(move.move_line_ids.read(['quantity', 'lot_id', 'write_date']), stock_before)

    def test_historical_kit_full_invoice_keeps_component_lots(self):
        if 'mrp.bom' not in self.env:
            self.skipTest('mrp is not installed in this database')
        kit, component_a, component_b, lot_a1, lot_a2, lot_b1 = self._kit_fixture()
        order = self._deliver_kit(kit, component_a, component_b, lot_a1, lot_a2, lot_b1)
        invoice = order.with_context(default_journal_id=self.journal.id)._create_invoices()
        item = invoice.invoice_line_ids.filtered(lambda row: row.product_id == kit)
        self.assertEqual(item.quantity, 3)
        self.assertFalse(item.cantidad_lote)
        details = item.get_lote_lines()
        self.assertEqual(
            {row['nombre']: row['cantidad'] for row in details.values()},
            {'KIT-A-1': 2, 'KIT-A-2': 1, 'KIT-B-1': 6},
        )
        self.assertTrue(all(row['traceability_status'] == 'historical' for row in details.values()))
        amounts = item._l10n_cl_get_line_amounts()
        rows = item._get_invoice_lot_report_rows(amounts)
        self.assertEqual([row['subtotal'] for row in rows], [amounts['price_line_document'], 0, 0])
        self.assertEqual([row['price_unit'] for row in rows], [amounts['price_item_document'], 0, 0])

    def test_historical_kit_partial_is_unknown(self):
        if 'mrp.bom' not in self.env:
            self.skipTest('mrp is not installed in this database')
        kit, component_a, component_b, lot_a1, lot_a2, lot_b1 = self._kit_fixture()
        order = self._deliver_kit(kit, component_a, component_b, lot_a1, lot_a2, lot_b1)
        line = order.order_line.filtered(lambda row: row.product_id == kit)
        invoice = self.env['account.move'].create({
            'move_type': 'out_invoice', 'partner_id': self.partner.id,
            'journal_id': self.journal.id, 'invoice_date': fields.Date.today(),
            'invoice_line_ids': [Command.create(line._prepare_invoice_line(quantity=2))],
        })
        item = invoice.invoice_line_ids
        self.assertEqual(item.quantity, 2)
        self._assert_unknown(item)

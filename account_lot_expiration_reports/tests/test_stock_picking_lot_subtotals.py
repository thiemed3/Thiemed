from unittest.mock import patch

from odoo import Command
from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestStockPickingLotSubtotals(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.env.company
        cls.currency = cls.company.currency_id
        cls.picking_type = cls.env.ref('stock.picking_type_out')
        cls.location_src = cls.picking_type.default_location_src_id
        cls.location_dest = cls.picking_type.default_location_dest_id
        cls.unit_uom = cls.env.ref('uom.product_uom_unit')
        cls.partner = cls.env['res.partner'].create({
            'name': 'Lot Subtotals Partner',
            'country_id': cls.env.ref('base.cl').id,
        })
        cls.product = cls.env['product.product'].create({
            'name': 'Lot Subtotals Product',
            'is_storable': True,
            'tracking': 'lot',
            'list_price': 100.0,
            'uom_id': cls.unit_uom.id,
        })
        cls.lot_a = cls.env['stock.lot'].create({
            'name': 'LOT-SUBTOTAL-A',
            'product_id': cls.product.id,
        })
        cls.lot_b = cls.env['stock.lot'].create({
            'name': 'LOT-SUBTOTAL-B',
            'product_id': cls.product.id,
        })
        cls.lot_c = cls.env['stock.lot'].create({
            'name': 'LOT-SUBTOTAL-C',
            'product_id': cls.product.id,
        })
        cls.box_uom = cls.env['uom.uom'].create({
            'name': 'Test Box (10 units)',
            'relative_uom_id': cls.unit_uom.id,
            'relative_factor': 10.0,
        })

    def _create_move(self, line_specs, product_uom_qty):
        picking = self.env['stock.picking'].create({
            'picking_type_id': self.picking_type.id,
            'location_id': self.location_src.id,
            'location_dest_id': self.location_dest.id,
            'partner_id': self.partner.id,
        })
        line_commands = []
        for quantity, lot, uom in line_specs:
            line_commands.append(Command.create({
                'product_id': self.product.id,
                'product_uom_id': uom.id,
                'quantity': quantity,
                'lot_id': lot.id if lot else False,
                'location_id': self.location_src.id,
                'location_dest_id': self.location_dest.id,
            }))
        move = self.env['stock.move'].create({
            'product_id': self.product.id,
            'product_uom': self.unit_uom.id,
            'product_uom_qty': product_uom_qty,
            'picking_id': picking.id,
            'location_id': self.location_src.id,
            'location_dest_id': self.location_dest.id,
            'move_line_ids': line_commands,
        })
        return move

    def _move_amount(self, total_amount, **extra):
        amounts = {
            'price_unit': 100.0,
            'discount': 0.0,
            'total_discount': '0',
            'total_amount': total_amount,
        }
        amounts.update(extra)
        return amounts

    def test_even_lots_split_move_subtotal(self):
        move = self._create_move(
            [(1.0, self.lot_a, self.unit_uom), (1.0, self.lot_b, self.unit_uom)],
            2.0,
        )
        result = move.picking_id._l10n_cl_split_move_amount_by_lots(
            move, self._move_amount(219102.0), self.currency,
        )
        amounts = [result[line]['total_amount'] for line in move.move_line_ids.sorted('id')]
        self.assertEqual(amounts, [109551.0, 109551.0])
        self.assertEqual(sum(amounts), 219102.0)

    def test_uneven_lots_keep_exact_residual(self):
        move = self._create_move(
            [
                (1.0, self.lot_a, self.unit_uom),
                (1.0, self.lot_b, self.unit_uom),
                (1.0, self.lot_c, self.unit_uom),
            ],
            3.0,
        )
        result = move.picking_id._l10n_cl_split_move_amount_by_lots(
            move, self._move_amount(100.0), self.currency,
        )
        amounts = [result[line]['total_amount'] for line in move.move_line_ids.sorted('id')]
        self.assertEqual(amounts, [33.0, 33.0, 34.0])
        self.assertEqual(sum(amounts), 100.0)

    def test_lots_in_different_uom_are_converted(self):
        move = self._create_move(
            [(1.0, self.lot_a, self.box_uom), (5.0, self.lot_b, self.unit_uom)],
            15.0,
        )
        result = move.picking_id._l10n_cl_split_move_amount_by_lots(
            move, self._move_amount(150.0), self.currency,
        )
        amounts = [result[line]['total_amount'] for line in move.move_line_ids.sorted('id')]
        self.assertEqual(amounts, [100.0, 50.0])
        self.assertEqual(sum(amounts), 150.0)
        self.assertEqual(
            [result[line]['price_unit'] for line in move.move_line_ids.sorted('id')],
            [1000.0, 100.0],
        )

    def test_small_subtotal_never_reverses_last_lot_sign(self):
        move = self._create_move([
            (1.0, self.lot_a, self.unit_uom),
            (1.0, self.lot_b, self.unit_uom),
            (1.0, self.lot_c, self.unit_uom),
            (1.0, False, self.unit_uom),
        ], 4.0)
        for sign in (1, -1):
            with self.subTest(sign=sign):
                result = move.picking_id._l10n_cl_split_move_amount_by_lots(
                    move, self._move_amount(sign * 2.0), self.currency,
                )
                amounts = [result[line]['total_amount'] for line in move.move_line_ids.sorted('id')]
                self.assertEqual(sum(amounts), sign * 2.0)
                self.assertTrue(all(amount * sign >= 0 for amount in amounts))

    def test_fractional_quantities_and_trailing_zero_keep_residual(self):
        move = self._create_move([
            (0.25, self.lot_a, self.unit_uom),
            (0.75, self.lot_b, self.unit_uom),
            (0.0, self.lot_c, self.unit_uom),
        ], 1.0)
        result = move.picking_id._l10n_cl_split_move_amount_by_lots(
            move, self._move_amount(101.0), self.currency,
        )
        self.assertEqual(
            [result[line]['total_amount'] for line in move.move_line_ids.sorted('id')],
            [25.0, 76.0, 0.0],
        )

    def test_single_lot_keeps_amount_and_does_not_mutate_source(self):
        move = self._create_move([(2.0, self.lot_a, self.unit_uom)], 2.0)
        move_amounts = self._move_amount(219103.0)
        original = dict(move_amounts)
        result = move.picking_id._l10n_cl_split_move_amount_by_lots(
            move, move_amounts, self.currency,
        )
        self.assertEqual(result[move.move_line_ids], original)
        self.assertEqual(move_amounts, original)
        self.assertIsNot(result[move.move_line_ids], move_amounts)

    def test_discount_fields_are_preserved_on_each_lot(self):
        move = self._create_move(
            [(1.0, self.lot_a, self.unit_uom), (1.0, self.lot_b, self.unit_uom)],
            2.0,
        )
        move_amounts = self._move_amount(
            180.0,
            discount=10.0,
            total_discount='20',
            price_unit_disc=90.0,
        )
        result = move.picking_id._l10n_cl_split_move_amount_by_lots(
            move, move_amounts, self.currency,
        )
        for line_amounts in result.values():
            self.assertEqual(line_amounts['discount'], 10.0)
            self.assertEqual(line_amounts['total_discount'], '20')
            self.assertEqual(line_amounts['price_unit_disc'], 90.0)
            self.assertEqual(line_amounts['total_amount'], 90.0)

    def test_zero_quantity_lot_has_no_amount(self):
        move = self._create_move(
            [(0.0, self.lot_a, self.unit_uom), (2.0, self.lot_b, self.unit_uom)],
            2.0,
        )
        result = move.picking_id._l10n_cl_split_move_amount_by_lots(
            move, self._move_amount(200.0), self.currency,
        )
        amounts = [result[line]['total_amount'] for line in move.move_line_ids.sorted('id')]
        self.assertEqual(amounts, [0.0, 200.0])
        self.assertEqual(sum(amounts), 200.0)

    def test_zero_total_weight_does_not_create_amounts(self):
        move = self._create_move(
            [(0.0, self.lot_a, self.unit_uom), (0.0, self.lot_b, self.unit_uom)],
            0.0,
        )
        result = move.picking_id._l10n_cl_split_move_amount_by_lots(
            move, self._move_amount(200.0), self.currency,
        )
        amounts = [result[line]['total_amount'] for line in move.move_line_ids.sorted('id')]
        self.assertEqual(amounts, [0.0, 0.0])

    def test_negative_total_amount_keeps_credit_sign(self):
        move = self._create_move(
            [(1.0, self.lot_a, self.unit_uom), (1.0, self.lot_b, self.unit_uom)],
            2.0,
        )
        result = move.picking_id._l10n_cl_split_move_amount_by_lots(
            move, self._move_amount(-100.0), self.currency,
        )
        amounts = [result[line]['total_amount'] for line in move.move_line_ids.sorted('id')]
        self.assertEqual(amounts, [-50.0, -50.0])
        self.assertEqual(sum(amounts), -100.0)

    def test_negative_lot_quantity_is_rejected_by_odoo(self):
        move = self._create_move(
            [(1.0, self.lot_a, self.unit_uom), (1.0, self.lot_b, self.unit_uom)],
            2.0,
        )
        with self.assertRaises(UserError):
            move.move_line_ids[0].quantity = -1.0

    def test_effective_lot_quantities_match_move_quantity(self):
        move = self._create_move(
            [(1.0, self.lot_a, self.box_uom), (5.0, self.lot_b, self.unit_uom)],
            15.0,
        )
        effective_qty = sum(
            line.product_uom_id._compute_quantity(
                line.quantity, move.product_uom, rounding_method='HALF-UP',
            )
            for line in move.move_line_ids
        )
        self.assertEqual(effective_qty, 15.0)
        self.assertEqual(move.quantity, effective_qty)

    def test_pdf_values_keep_dte_feeding_amounts(self):
        iva = self.env['account.tax'].search([
            ('company_id', '=', self.company.id),
            ('type_tax_use', '=', 'sale'),
            ('amount', '=', 19.0),
        ], limit=1)
        self.assertTrue(iva, 'Se requiere el impuesto IVA 19% de venta para esta prueba')
        sale_order = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'currency_id': self.currency.id,
            'order_line': [Command.create({
                'product_id': self.product.id,
                'product_uom_qty': 2.0,
                'price_unit': 100.0,
                'discount': 10.0,
                'tax_ids': [Command.set(iva.ids)],
            })],
        })
        with patch.object(type(self.env['base.automation']), '_process', return_value=True):
            sale_order.with_context(send_email=False).action_confirm()
        picking = sale_order.picking_ids
        move = picking.move_ids
        self.env['stock.move.line'].create({
            'move_id': move.id,
            'product_id': self.product.id,
            'product_uom_id': self.unit_uom.id,
            'quantity': 1.0,
            'lot_id': self.lot_a.id,
            'location_id': move.location_id.id,
            'location_dest_id': move.location_dest_id.id,
        })
        self.env['stock.move.line'].create({
            'move_id': move.id,
            'product_id': self.product.id,
            'product_uom_id': self.unit_uom.id,
            'quantity': 1.0,
            'lot_id': self.lot_b.id,
            'location_id': move.location_id.id,
            'location_dest_id': move.location_dest_id.id,
        })

        amounts_before = picking._l10n_cl_get_tax_amounts()
        pdf_values = picking._prepare_pdf_values()

        self.assertEqual(pdf_values['amounts'], amounts_before[0])
        self.assertEqual(pdf_values['total_line_amounts'], amounts_before[2])
        self.assertEqual(picking._l10n_cl_get_tax_amounts(), amounts_before)
        self.assertEqual(len(pdf_values['lot_line_amounts']), 2)
        self.assertEqual(amounts_before[2][move]['total_amount'], 180.0)
        self.assertEqual(amounts_before[0]['vat_amount'], 34.0)
        self.assertEqual(amounts_before[0]['total_amount'], 214.0)
        for line_amounts in pdf_values['lot_line_amounts'].values():
            self.assertEqual(line_amounts['total_amount'], 90.0)
            self.assertEqual(line_amounts['price_unit'], 100.0)
            self.assertEqual(line_amounts['discount'], 10.0)
        self.assertEqual(
            sum(v['total_amount'] for v in pdf_values['lot_line_amounts'].values()),
            amounts_before[2][move]['total_amount'],
        )

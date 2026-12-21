Invoice lot traceability
========================

Financial quantities are provided by Odoo's sale invoice policy. Individual
stock move lines never replace ``quantity`` in ``_prepare_invoice_line``.
The optional values supported by the standard method remain supported.

For new tracked-product customer invoice lines, ``cantidad_lote`` contains a
versioned ``thiemed.invoice.lots/1`` snapshot. This is auxiliary report data,
not an input to accounting, tax computation, delivery quantities or DTE.
Only completed deliveries and linked, completed returns accepted by the sale
stock flow contribute to the stock balance. Quantities are converted to the
invoice UoM. Active draft and posted invoices reserve their proven quantities;
cancelled documents do not. Linked credits release only proven allocations.

A lot allocation is recorded only when it is unique: the whole remaining
balance, or a quantity belonging to a single available lot. Multiple-lot
partial invoices and credits without an exact association are deliberately
not assigned by FIFO, move ordering or proportional guessing. Their report
has one row labelled ``Sin asignación inequívoca`` (translated by Odoo), with
the full accounting quantity and unchanged monetary values.

Historical invoice lines with no versioned snapshot (``cantidad_lote`` empty or
the legacy name/quantity map) are rendered by a read-only fallback. It shows the
lots only when the completed deliveries minus linked, completed returns match
the invoice quantity exactly and every lot is known. Partial or negative
balances, missing lots and unlinked returns are not guessed, so those lines keep
``Sin asignación inequívoca``. The fallback never writes the database, never
fills the legacy field and is not a backfill.

The fallback is deliberately not used for a new line whose versioned snapshot is
``unknown``, nor for an ``invalid`` snapshot (corrupt or out of date after a
product, UoM, sale link, document type or quantity change). Those remain
unassigned. Copying an invoice does not copy its consumed allocation, and valid
snapshots are not reconstructed from later deliveries or returns.

Phantom kits keep their previous component/lot presentation only when every BOM
component nets exactly to ``bom quantity * invoice quantity`` after linked
returns; otherwise the line is unassigned. Kit component lots are not presented
as lots of the invoiced kit itself, and kits never receive a lot snapshot.

``is_factured`` is retained for compatibility, but neither invoice quantities
nor this traceability calculation depend on it. The legacy ``action_post``
implementation is intentionally unchanged. Repairing historical flags or
documents, or introducing a workflow to explicitly assign ambiguous partial
lots, requires a separate decision; this module does not invent that data.

Invoice lot amounts and currencies (PDF)
=======================================

``_get_invoice_lot_report_rows`` prepares read-only copies for QWeb. It reuses
``price_line_document`` and ``price_item_document`` from the Chilean standard
line preparation, rather than recalculating the subtotal from quantity and
unit price. Proven ordinary-product lots (including the exact historical
fallback) receive proportional subtotals and discount amounts. Each share is
rounded in the presented currency; the last positive-quantity lot absorbs the
residual. Zero-quantity lots receive no amount, and rounding cannot reverse
the final lot's sign. Unit price and discount percentage remain per-unit values.

The monetary widget uses ``main_currency`` consistently: company currency for
domestic invoices, even when the invoice is in USD/EUR/UF; invoice currency for
export documents. The PDF discount is prepared in that same currency from the
localized net base. A 100% discount keeps the pre-discount unit price (using the
invoice's stored exchange rate if necessary). No current exchange-rate lookup
is introduced during reprinting.

Kit components retain their existing lot/component presentation with the kit
amount on the first row and zero amounts on following rows. Their quantities
must not be used as monetary weights for the kit. Unknown/invalid allocations
keep one row with the full localized line amount.

This helper does not change the shared ``_l10n_cl_get_line_amounts`` override,
tax calculations, accounting entries, stored lot snapshots or DTE XML templates.
Execution evidence, setup requirements and limitations are recorded in
``VALIDATION.md``.

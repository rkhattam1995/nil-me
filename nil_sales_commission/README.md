# NIL Sales Commission (Odoo 17)

## Architecture

This is a standalone custom module. It does **not** modify `cost.details`.

It adds:

- New model: `nil.sales.commission`
- Minimal extension of: `crm.lead`
- Accounting integration through: `account.move`

## Commission rule

For every won CRM opportunity:

- Salesperson = `crm.lead.user_id`
- Training value = `crm.lead.total_training_price`
- Commission = 5% of training value
- One commission record per lead

Pending commissions create **no accounting entry**.

When **Mark Paid** is clicked, the module creates and posts a journal entry:

- Debit: Commission Expense Account
- Credit: Payment / Credit Account

The commission then becomes Paid and stores the journal entry reference.

## Historical protection

Pending commissions are updated automatically if the won lead's salesperson or training value changes.

Once a commission is Paid, it is treated as a historical snapshot and is not automatically changed by later lead edits.

## Security

A dedicated group is created:

`NIL ME / Commission Manager`

Only this group has access to the commission model and menus.

By default the module assigns this group to Odoo's standard `Administrator` user (`base.user_admin`).
If your personal login is a different Odoo user, assign **Commission Manager** to your user and remove it from Administrator if needed.

## Menu

CRM > Commissions > Commission Ledger
CRM > Commissions > Analysis

## Important dependency on your existing customization

Your existing CRM customization must already provide:

`crm.lead.total_training_price`

The module reads that field dynamically and does not redefine it.


## Invoicing trigger
A commission is created only when a customer invoice linked to the CRM opportunity through its Sales Order is posted. Marking the opportunity Won does not create a commission. If the last posted invoice is reset to draft/cancelled, an unpaid Pending commission is cancelled.

## Invoiced Training preview

Under **CRM > Commissions > Training – Invoiced**, a Commission Manager can
create a private policy selecting the salesperson, companies, policy dates,
USD target/minimum, margin bands and commission rates. Policy data is stored
in Odoo rather than source control. Special projects and invoices can be
excluded explicitly. The minimum may be applied from the invoice crossing
it, or retrospectively to the policy period, as configured.

**Calculate Invoiced** produces a read-only, temporary report based on
posted external customer training invoices, before tax, across the selected
companies. Each logical invoice appears once. Different companies' different
invoices are not merged merely because their invoice numbers match.
Both Cash and CLC use the original LCP Rate Card, including an explicitly
entered Rate Card/Seat multiplied by seats when the computed Cash card is zero.
The invoiced portion is allocated proportionately to billed contract revenue
and capped by original training record, including earlier and other-owner invoices. Linked posted
credit notes reduce invoiced amounts as of the policy end date. Missing
currency rates, ambiguous course allocation, and mixed PS/training invoices
require review rather than an automatic estimate. Unlinked credit notes
are flagged separately. The legacy commission ledger, payment processing,
and journal entries are not recalculated by this preview. The legacy
backfill runs on new installs only, not when this module is upgraded.

### Verification

Pure calculation tests:
`python -m unittest discover -s nil_sales_commission/tests -v`.
Before deploying, install/upgrade the module in a representative Odoo 17
test database and verify training # / invoice # mapping, downpayments,
partial refunds, currency conversion and access rights with real documents.

## Automatic policy (collected course invoices)

Enable **Automatic Ledger** on a policy under **CRM > Commissions > Training –
Invoiced** to make it the only commission rule of that salesperson. All
rates, margins and minimums are entered there and stored in Odoo only.

- Courses only. Professional Services invoices are ignored; add special
  programs to the policy exclusions.
- CLC basis: invoiced share of the LCP Rate Card. Cash basis: untaxed amount
  invoiced. Both net of credit notes, in USD.
- Rate: selected by the profit margin shown in the LCP.
- An invoice without a course link is used only when the deal has one course,
  or when it equals the total of all its courses. It is never split.
- After each payment, every hour, and before each approval or payment, fully collected invoices
  enter the ledger as Draft. Partial collections, "In payment" invoices and
  advances without a paid final invoice stay out.
- **Paid In** and its fixed rate set the salesperson's payout currency (AED at
  3.6725 when empty). The payment journal entry uses the same amount.
- The minimum counts every posted course invoice in the policy period.
- The late deduction applies per full month between due date and collection.
- Approve or Reject each row. Rejected rows stay rejected. If the figures
  change after approval, the row returns to Draft. Paid rows never change.
- Unpaid rows created by the older rules for this salesperson are hidden.

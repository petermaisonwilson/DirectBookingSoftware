# Build 302 v3 - Milestone 1: customer documents and communications

Scope: canonical reservation documents and manually approved email, not automatic
notifications or a new booking/pricing workflow. No schema changes are required.

## Operator workflow
- From an enquiry/booking, Customer document opens a printable customer-safe
  summary (confirmation, revised confirmation or cancellation as appropriate).
- A current receipt has Payment acknowledgement and Compose receipt email.
  Voided receipts cannot be issued again; completed refunds and approved refunds
  are distinguished. The document uses stored amounts, not current Setup rates.
- From Customer communications, choose Compose current customer document or
  Free-text email, review the actual recipient, subject and message; Send or Cancel.
  Every preview, approval/cancellation and result is retained under the same
  reservation history. Copy an historic message to review and send a new one.
- Document and receipt text deliberately excludes internal notes, private
  manual-discount amounts/reasons, and payment correction reasons. When a
  customer-safe breakdown cannot reconcile without disclosing a private
  adjustment, the agreed Element total is shown instead.
- Print / save as PDF uses the browser. The email contains the document text;
  attachment upload is not implemented. Historical message copies are exact prior
  text and must be reviewed again against the current reservation.

## Email deployment configuration
The proposed transport is standard SMTP with implicit TLS; select an actual
provider and verified sender per client before live delivery is enabled.
DBS_SMTP_CONFIG_JSON is a server-side secret, keyed by numeric company ID as a
string, with fields host, port (default 465), sender, username, password.
Do not place actual credentials in the repository or audit history.
Absent/invalid config fails closed. No client can supply the SMTP host or sender
via the browser. The provider may accept a message without guaranteeing inbox
delivery. Failures with ambiguous delivery are recorded as uncertain and must
be checked before a staff member deliberately resends. An interrupted attempt
after approval is not retried automatically.

This work contains no automatic emails or background jobs; the approved message
is recorded before sending, under the tenant lock, so repeated submissions cannot
send twice. No actual provider or live client sender has been selected/configured.

## Acceptance checks
1. Compare multi-Element dates, people, extras, total and balance with the booking;
   print/save PDF; check that a changed Setup rate does not rewrite it.
2. Amend a booking, inspect revised confirmation; private discount/memo must
   not appear. For daily Elements the shown final date is inclusive.
3. Print an individual receipt; cancel a booking and verify the cancellation
   shows approved refund separately from actual recorded refunds.
4. Compose document and free-text messages, review, cancel, review/send in a
   controlled test transport, and inspect complete history and copy/resend.
5. Check unconfigured provider fails with no delivery, duplicate approval sends
   once, stale document approval refuses, and cross-client/customer access fails.
6. Verify real SMTP delivery to an explicitly authorised test address only
   after the provider/sender is agreed.

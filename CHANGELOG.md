# Changelog

## [Unreleased]

## [0.1.0] - 2026-12-06

### Added
- First version: converts American Express (Germany) monthly card
  statements (PDF, through `pdftotext -layout`, or extracted `.txt`) to an
  OFX credit-card statement (`CCSTMTRS`) with the issuer in `<FI>`, the card
  number from the statement as the account, the statement's period and
  opening and closing balances.
- Both statement layouts (credits marked `GUTSCHRIFT` or `CR`), credit
  balances, payments received, refunds, foreign-currency rows and
  supplementary-card sections.
- Checks that fail the conversion with a reason instead of guessing: card
  number, period and balance summary present and unique; the summary adds
  up; the rows add up to its credits and charges and to every section's
  subtotal; amounts have exactly two decimals (sub-cent amounts refused).
- `MEMO_FORMAT_VERSION` (currently 1): the payee/memo format is documented
  in the README, logged with the plugin version, and pinned by a golden
  test.

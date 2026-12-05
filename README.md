# American Express plugin for ofxstatement

Converts **American Express** (Germany) monthly card statements
(*Monatsabrechnung*, PDF) to an OFX credit-card statement for import into
GnuCash, Autobook or other personal finance software.

[ofxstatement](https://github.com/kedder/ofxstatement) is a tool to convert
proprietary bank statements to OFX format. This plugin needs ofxstatement
0.9.4 or later (credit-card statements, issuer, exact amounts, reproducible
output).


## Supported statements

The German monthly statement of an American Express card, in both layouts
seen so far:

| Layout | Recognised by |
|--------|---------------|
| current | credits marked `GUTSCHRIFT` |
| older (earlier statements, some issued by American Express Services Europe Limited) | credits marked `CR` |

Both have the same structure and are read by the same rules. The plugin
has been checked against real statements of both layouts; the tests use
synthetic fixtures only.

The PDF must have a text layer; statements downloaded from the Amex online
account qualify.


## Requirements

- [ofxstatement](https://github.com/kedder/ofxstatement) 0.9.4 or later
  (installed with the plugin)
- **`pdftotext`** from [poppler-utils](https://poppler.freedesktop.org/)
  (`apt install poppler-utils`, `brew install poppler`). The statement is a
  table whose columns (dates, details, foreign amount, EUR amount, credit
  marker) are told apart by their position; `pdftotext -layout` keeps them,
  pdfplumber's text extraction does not. Without it the conversion fails
  with a message saying so.

```
pip install ofxstatement-amex
```

Or from source:

```
git clone https://github.com/Ralphovi/ofxstatement-amex
cd ofxstatement-amex
python -m venv .venv
.venv/bin/pip install -e ".[dev]"
```


## Usage

```
ofxstatement convert -t amex statement.pdf statement.ofx
```

A `.txt` file is read as text already extracted with
`pdftotext -layout statement.pdf statement.txt`.

`DTSERVER` is written by ofxstatement, not by the plugin: it is the
conversion time unless `SOURCE_DATE_EPOCH` is set. For a reproducible file
(the same input gives the same bytes), set it:

```
SOURCE_DATE_EPOCH=0 ofxstatement convert -t amex statement.pdf statement.ofx
```

All amounts on the statement have two decimals, so `exact_amounts` makes no
difference; an amount with more decimals is refused (see below).


## What is written

A credit-card statement: `CREDITCARDMSGSRSV1` / `CCSTMTRS`.

| OFX | Source |
|-----|--------|
| `<FI><ORG>` / `<FID>` | `AMEX` / `3101`, the values American Express's own OFX service uses; constant, so the card keeps its identity when the issuing entity changes |
| `CCACCTFROM/ACCTID` | the card number in the page header under *Ihre Karten-Nr.*, as printed (`xxxx-xxxxxx-12345`: Amex masks all but the last five digits). Every page with transactions must name it, and every page the same. |
| `CURDEF` | `EUR` (the statement's amount column must be *Betrag EUR*) |
| `DTSTART` / `DTEND` | *Abrechnungszeitraum vom … bis …*: the statement's period, not the first and last transaction |
| `LEDGERBAL` | *Neuer Saldo*, as of the period's last day |
| opening balance (`start_balance`) | *Saldo der letzten Abrechnung* (ofxstatement checks the lines against it; OFX 1 has no element for it) |

Balances are from the card holder's view: an amount owed to Amex is
**negative**, a credit balance (printed with `CR`) positive. Charges are
negative lines, credits (payments received, refunds) positive ones.

### Lines

Each row of the statement, payments received included, is one `STMTTRN`:

| OFX | Source |
|-----|--------|
| `DTPOSTED` | *Buchungsdatum* (booking date), see below |
| `DTUSER` | *Umsatz vom* (transaction date) |
| `TRNAMT` | *Betrag EUR*, negative unless the row is marked as a credit |
| `TRNTYPE` | `PAYMENT` for a credit whose text says `ERHALTEN` (*Zahlung/Überweisung erhalten*, *Lastschrift erhalten*), `CREDIT` for other credits (refunds), `DEBIT` otherwise |
| `NAME`, `MEMO`, `FITID` | see the memo format below |

A row is a credit when it is marked `CR` or `GUTSCHRIFT`, right-aligned
under the amount column, on the row itself or on one of its detail lines.

Years: rows show day and month only. The booking date is placed in the year
that puts it nearest to the statement period, the transaction date in the
year that puts it nearest to the booking date.

Amex lists the odd row with a booking date the day before the period
starts. Its amount is in the statement's balances, so it is posted
(`DTPOSTED`) on the period's first day, with a warning; `DTUSER` keeps the
printed transaction date. A row booked more than 7 days before the period,
or after it, fails the conversion.

Rows of a supplementary card (a section headed with another card number)
are lines of the same account; their memo starts with that card number.

### Checks

The conversion fails (`ParseError`, with the reason) instead of guessing
when:

- the card number, the period, or the balance summary cannot be found or
  read, or the statement states more than one of them; a page with
  transactions has no card number, or the pages differ in the card number
  or the statement date;
- the summary does not add up (previous balance − credits + new charges =
  new balance), or credits or charges are marked `CR`;
- the rows do not add up to the summary's credits and new charges, or a
  section's rows (*Saldo des laufenden Monats für …*, *Saldo sonstige
  Transaktionen*) do not add up to its subtotal: a row was missed or
  misread;
- a line starting with two dates cannot be read as a row, its amount is not
  under *Betrag EUR* (or more than one is), a subtotal cannot be read, or a
  card section (*Saldo des laufenden Monats für …*) has no readable card
  number;
- an amount has other than two decimals (**sub-cent amounts are refused**,
  never rounded) or cannot be read;
- a date is invalid, or a row is booked after the period or more than 7
  days before it;
- `pdftotext` is missing or cannot read the file.


## Payee, memo and transaction IDs (memo format 1)

The payee and memo are part of this plugin's output contract: the
transaction ID is derived from them, and a consumer that recognises a
re-converted line by its date, amount and memo relies on both staying the
same. The format is versioned as `MEMO_FORMAT_VERSION` (exported by the
package, currently **1**, logged with the plugin version on every
conversion); any change to it bumps the version and is noted in the
CHANGELOG. A golden test pins it.

A row is its line on the statement plus the detail lines below it, up to
the next blank line, row or section line. Whitespace runs in every text are
collapsed to one space.

- `NAME` (payee): the row's details column (merchant and place), its
  cells joined with one space, e.g. `EXAMPLE SHOP MUSTERSTADT`. Not
  shortened to OFX 1's 32 characters (ofxstatement does not shorten it
  either), so it can be longer.
- `MEMO`: the parts below joined with ` | `; no `MEMO` element when there
  are none:
  1. `Karten-Nr. <card>` for a supplementary card's row;
  2. `Fremdwährung <amount>` when the row has a foreign-currency amount,
     as printed (`120.00`);
  3. each detail line, without the credit marker (e.g. the currency name,
     `Referenzwechselkurs 1.0897 + Entgelt in EUR 2,20`, ticket details, or
     `Karten-Nr. <card>` below a payment).
- `FITID`: the first 16 hex digits of the SHA-256 of the UTF-8 JSON array
  `[DTPOSTED, DTUSER, amount, NAME, MEMO, n]`, written without spaces and
  with non-ASCII characters as they are (Python's
  `json.dumps(…, ensure_ascii=False, separators=(",", ":"))`), e.g.
  `["2031-02-14","2031-02-13","-3.20","EXAMPLE CAFE MUSTERSTADT","",0]`:
  the dates as `YYYY-MM-DD` strings, the amount the signed decimal as a
  string (`"-112.34"`, `"250.00"`), an absent memo as `""`, and `n` the
  number of earlier rows of the statement with the same values (0 for the
  first), so identical rows get distinct IDs.


## Development

```
make            # tests, mypy, black, ruff
```

The tests use synthetic statements in `tests/samples/` (text laid out as
`pdftotext -layout` lays out the two layouts) and typeset them as PDFs at
run time to test the `pdftotext` path; those tests are skipped when
`pdftotext` is not installed. Each `*.txt` sample has its
`*.expected.ofx` (converted with `SOURCE_DATE_EPOCH=0`).

Never add a real statement, or anything copied from one, to the repository.


## License

This program is free software: you can redistribute it and/or modify
it under the terms of the GNU General Public License as published by
the Free Software Foundation, either version 3 of the License, or
(at your option) any later version.

This program is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
GNU General Public License for more details.

You should have received a copy of the GNU General Public License
along with this program.  If not, see <https://www.gnu.org/licenses/>.

Copyright (C) 2026  Eduard Ralph

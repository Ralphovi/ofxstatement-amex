# ofxstatement-amex - American Express card statement plugin for ofxstatement
# Copyright (C) 2026  Eduard Ralph
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.


from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version

#: Version of the payee/memo format this plugin writes (see README, "Payee,
#: memo and transaction IDs"). The payee and memo also feed the synthesised
#: transaction ID, so a consumer that recognises re-converted lines by date,
#: amount and memo depends on them staying the same. Any change to how payee
#: or memo are built must bump this number and be noted in the CHANGELOG; a
#: golden test pins the current format.
MEMO_FORMAT_VERSION = 1


def plugin_version() -> str:
    """Installed package version, or ``"unknown"`` when unavailable.

    Logged with :data:`MEMO_FORMAT_VERSION` at the start of every conversion,
    so the convert output shows which install ran and which memo format it
    wrote.
    """
    try:
        return _pkg_version("ofxstatement-amex")
    except PackageNotFoundError:
        return "unknown"

"""Strict parser for the supported IBKR Activity Flex export structure.

Original bytes and attribute strings are retained. Unknown structures fail closed;
known ancillary sections are retained but never promoted to broker transactions.
"""
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import MappingProxyType
from typing import Mapping, Tuple


class FlexParseError(ValueError):
    """Malformed, incomplete or unsupported Flex data; no partial result returned."""


KINDS = ('trade', 'order', 'cash', 'corporate_action')
REQUIRED_SECTIONS = ('Trades', 'CashTransactions', 'CorporateActions')
ANCILLARY = {'AccountInformation': None, 'StmtFunds': 'StatementOfFundsLine',
             'ConversionRates': 'ConversionRate', 'Transfers': 'Transfer',
             'OpenPositions': 'OpenPosition'}
DECIMAL = re.compile(r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?\Z')


def _attributes(element):
    return MappingProxyType(dict(element.attrib))


@dataclass(frozen=True)
class Record:
    kind: str
    account_id: str
    statement_index: int
    locator: str
    tag: str
    attributes: Mapping[str, str]


@dataclass(frozen=True)
class Statement:
    attributes: Mapping[str, str]
    section_attributes: Mapping[str, Mapping[str, str]]
    records: Tuple[Record, ...]
    ancillary_records: Tuple[Record, ...]


@dataclass(frozen=True)
class ParsedFlex:
    original_xml: bytes
    root_attributes: Mapping[str, str]
    container_attributes: Mapping[str, str]
    statements: Tuple[Statement, ...]

    @property
    def records(self):
        return tuple(record for statement in self.statements for record in statement.records)

    @property
    def counts(self):
        result = dict.fromkeys(KINDS, 0)
        for record in self.records:
            result[record.kind] += 1
        return result

    @property
    def counts_by_account(self):
        result = {}
        for statement in self.statements:
            account = statement.attributes['accountId']
            result.setdefault(account, dict.fromkeys(KINDS, 0))
            for record in statement.records:
                result[account][record.kind] += 1
        return result


class _NoDeclarations(ET.TreeBuilder):
    def doctype(self, name, pubid, system):
        raise FlexParseError('DOCTYPE/entity declarations are unsupported')

    def pi(self, target, text):
        raise FlexParseError('Processing instructions are unsupported')


def _required(element, name, locator):
    value = element.get(name)
    if value is None or not value.strip() or value != value.strip():
        raise FlexParseError('{}: missing or invalid {}'.format(locator, name))
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise FlexParseError('{}: control character in {}'.format(locator, name))
    return value


def _structure(element, locator, leaf=False):
    if element.text and element.text.strip():
        raise FlexParseError(locator + ': unexpected element text')
    if element.tail and element.tail.strip():
        raise FlexParseError(locator + ': unexpected trailing text')
    if leaf and len(element):
        raise FlexParseError(locator + ': nested record elements are unsupported')


def _account(element, account, locator):
    if _required(element, 'accountId', locator) != account:
        raise FlexParseError(locator + ': accountId differs from enclosing statement')


def _count(element, locator, required=False):
    if required or 'count' in element.attrib:
        value = _required(element, 'count', locator)
        if not re.fullmatch(r'[0-9]+', value) or int(value) != len(element):
            raise FlexParseError(locator + ': count does not match child elements')


def _record(element, section, account, statement_index, locator):
    _structure(element, locator, leaf=True)
    _account(element, account, locator)
    detail = _required(element, 'levelOfDetail', locator)
    if section == 'Trades':
        if element.tag == 'Trade' and detail == 'EXECUTION':
            kind = 'trade'
        elif element.tag in ('Trade', 'Order') and detail == 'ORDER':
            kind = 'order'
        else:
            raise FlexParseError(locator + ': unsupported trade tag or levelOfDetail')
    else:
        expected, kind = {'CashTransactions': ('CashTransaction', 'cash'),
                          'CorporateActions': ('CorporateAction', 'corporate_action')}[section]
        if element.tag != expected or detail != 'DETAIL':
            raise FlexParseError(locator + ': unsupported record tag or levelOfDetail')
    if kind == 'order':
        key = 'ibOrderID' if element.get('ibOrderID') else 'orderID'
        _required(element, key, locator)
    else:
        _required(element, 'transactionID', locator)
    _required(element, 'currency', locator)
    _required(element, 'dateTime', locator)
    if kind == 'corporate_action':
        _required(element, 'actionID', locator)
    numeric = {'trade': ('quantity', 'tradePrice'), 'order': ('quantity',),
               'cash': ('amount',), 'corporate_action': ('quantity',)}[kind]
    for field in numeric:
        value = _required(element, field, locator)
        if not DECIMAL.fullmatch(value):
            raise FlexParseError('{}: invalid decimal {}'.format(locator, field))
    return Record(kind, account, statement_index, locator, element.tag, _attributes(element))


def parse_bytes(xml):
    """Parse a complete FlexQueryResponse or raise FlexParseError.

    Empty target sections are valid; absent target sections are incomplete.
    Record identity and financial strings are not normalised or deduplicated.
    """
    if not isinstance(xml, bytes):
        raise TypeError('XML input must be bytes')
    try:
        root = ET.fromstring(xml, parser=ET.XMLParser(target=_NoDeclarations()))
    except (ET.ParseError, LookupError) as error:
        raise FlexParseError('Malformed XML: {}'.format(error)) from error
    if root.tag != 'FlexQueryResponse' or root.get('type') != 'AF':
        raise FlexParseError('Expected an unnamespaced Activity FlexQueryResponse (type AF)')
    _structure(root, '/FlexQueryResponse')
    if len(root) != 1 or root[0].tag != 'FlexStatements':
        raise FlexParseError('Expected exactly one FlexStatements container')
    container = root[0]
    _structure(container, '/FlexQueryResponse/FlexStatements')
    _count(container, 'FlexStatements', required=True)
    if not len(container):
        raise FlexParseError('FlexStatements contains no statements')
    statements = []
    for index, statement in enumerate(container, 1):
        base = '/FlexQueryResponse/FlexStatements/FlexStatement[{}]'.format(index)
        if statement.tag != 'FlexStatement':
            raise FlexParseError(base + ': unsupported statement element')
        _structure(statement, base)
        account = _required(statement, 'accountId', base)
        _required(statement, 'fromDate', base)
        _required(statement, 'toDate', base)
        sections = {}
        records = []
        ancillary = []
        for section in statement:
            section_path = base + '/' + section.tag
            if section.tag not in REQUIRED_SECTIONS and section.tag not in ANCILLARY:
                raise FlexParseError(section_path + ': unsupported statement section')
            if section.tag in sections:
                raise FlexParseError(section_path + ': duplicate section')
            sections[section.tag] = _attributes(section)
            _structure(section, section_path)
            if section.tag != 'AccountInformation':
                _count(section, section_path)
            if section.tag in REQUIRED_SECTIONS:
                for row_index, element in enumerate(section, 1):
                    locator = section_path + '/{}[{}]'.format(element.tag, row_index)
                    records.append(_record(element, section.tag, account, index, locator))
            elif section.tag == 'AccountInformation':
                _structure(section, section_path, leaf=True)
                _account(section, account, section_path)
            else:
                for row_index, element in enumerate(section, 1):
                    locator = section_path + '/{}[{}]'.format(element.tag, row_index)
                    if element.tag != ANCILLARY[section.tag]:
                        raise FlexParseError(locator + ': unsupported ancillary record')
                    _structure(element, locator, leaf=True)
                    if 'accountId' in element.attrib:
                        _account(element, account, locator)
                    if section.tag == 'Transfers':
                        _account(element, account, locator)
                        for name in ('transactionID', 'date', 'type', 'direction', 'assetCategory'):
                            _required(element, name, locator)
                        if _required(element, 'levelOfDetail', locator) != 'TRANSFER':
                            raise FlexParseError(locator + ': unsupported transfer detail')
                        if not DECIMAL.fullmatch(_required(element, 'quantity', locator)):
                            raise FlexParseError(locator + ': invalid transfer quantity')
                        try:
                            datetime.strptime(element.get('date'), '%d-%b-%y')
                        except ValueError as error:
                            raise FlexParseError(locator + ': unsupported transfer date') from error
                    ancillary.append(Record('ancillary', account, index, locator,
                                            element.tag, _attributes(element)))
        missing = set(REQUIRED_SECTIONS) - set(sections)
        if missing:
            raise FlexParseError(base + ': missing sections: ' + ', '.join(sorted(missing)))
        statements.append(Statement(_attributes(statement), MappingProxyType(sections),
                                    tuple(records), tuple(ancillary)))
    return ParsedFlex(xml, _attributes(root), _attributes(container), tuple(statements))


def parse_file(path):
    """Read a pathlib-compatible path without modifying the source file."""
    return parse_bytes(Path(path).read_bytes())

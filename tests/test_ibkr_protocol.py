"""Exercise the pinned optional client and audit the messages SonicTrade sends on the wire."""

import asyncio
from importlib.util import find_spec
import struct

import pytest

from engine.ibkr_connection import BrokerConnection
from repository.user_store import BrokerEndpoint


@pytest.mark.skipif(find_spec('ib_async') is None, reason='optional IBKR dependency absent')
@pytest.mark.parametrize('compare', [False, True], ids=['diagnostic', 'nearby-strikes'])
def test_read_only_socket_protocol(compare):
    async def scenario():
        outbound = []
        subscriptions = {}
        cancellations = []
        errors = []
        finished = asyncio.Event()

        async def gateway(reader, writer):
            def send(*fields):
                payload = ('\0'.join(map(str, fields)) + '\0').encode()
                writer.write(struct.pack('>I', len(payload)) + payload)

            async def frame():
                size, = struct.unpack('>I', await reader.readexactly(4))
                return await reader.readexactly(size)

            try:
                assert await reader.readexactly(4) == b'API\0'
                assert (await frame()).startswith(b'v')
                send(178, '20261127 10:00:00 UTC')
                while True:
                    parts = (await frame()).decode().rstrip('\0').split('\0')
                    opcode = int(parts[0])
                    outbound.append(opcode)
                    if opcode == 71:  # Start API
                        assert parts[2] == '12'
                        send(9, 1, 100)
                        send(15, 1, 'PAPER-A,PAPER-B')
                    elif opcode == 61:  # Positions
                        send(61, 3, 'PAPER-A', 2, 'TEST', 'OPT', '20991215', 10,
                             'P', 100, '', 'USD', 'TEST PUT', 'TEST', -2, 1)
                        send(62, 1)
                    elif opcode == 62:  # Account summary
                        req = parts[2]
                        assert '$LEDGER:ALL' in parts[4]
                        for account in ('PAPER-A', 'PAPER-B'):
                            send(63, 1, req, account, 'BuyingPower', '100', 'CAD')
                        send(63, 1, req, 'All', '$LEDGER-CashBalance', '0.00', 'GBP')
                        send(63, 1, req, 'All', '$LEDGER-CashBalance', '100.25', 'USD')
                        send(64, 1, req)
                    elif opcode == 9:  # Exact ID or exact nearby option terms
                        req, con_id = parts[2:4]
                        opt, strike, under = con_id == '2', 10, 1
                        if con_id == '0':
                            assert compare and parts[4:7] == ['TEST', 'OPT', '20991215']
                            assert parts[8:11] == ['P', '100', 'SMART']
                            assert parts[12:15] == ['USD', '', 'TEST']
                            opt, strike = True, int(float(parts[7]))
                            assert strike in (7, 8, 9, 11, 12, 13)
                            if strike == 9:  # Listed metadata does not guarantee a valid combination.
                                send(4, 2, req, 200, 'No security definition', '')
                                continue
                            if strike == 11:  # A returned contract can still be a different security.
                                under = 99
                            con_id = str(100 + strike)
                        send(10, req, 'TEST', 'OPT' if opt else 'STK', '20991215' if opt else '',
                             strike if opt else 0, 'P' if opt else '', 'SMART', 'USD', 'TEST', '', 'TEST',
                             con_id, '.01', '100' if opt else '', '', 'SMART', '1', under if opt else 0,
                             'Test stock', '', '', '', '', '', 'UTC', '', '', '', '0', '0',
                             '0', 'TEST', 'STK', '', '', '', '1', '1', '1')
                        send(52, 1, req)
                    elif opcode == 78:  # Option series projections
                        req = parts[1]
                        assert compare and parts[2:] == ['TEST', '', 'STK', '1']
                        send(75, req, 'SMART', 1, 'TEST', 100, 1, '20991215', 9, 6, 7, 8, 9, 10, 11, 12, 13, 14)
                        send(75, req, 'OTHER', 1, 'TEST', 100, 1, '20991215', 2, 9.5, 10.5)
                        send(75, req, 'SMART', 1, 'TEST1', 100, 1, '20991215', 2, 9.5, 10.5)
                        send(76, req)
                    elif opcode == 1:  # Unpaid streaming subscription
                        req, con_id = parts[2:4]
                        assert parts[15:19] == ['0', '', '0', '0']
                        subscriptions[req] = int(con_id)
                        send(58, 1, req, 3 if con_id == '1' else 4)
                        send(1, 6, req, 66, '1.25', 10, 0)
                        if con_id != '2':
                            send(1, 6, req, 67, '1.40', 5, 0)
                        if con_id == '2':
                            send(21, req, 83, 0, '.25', '-.5', 1, 0, 0, 0, 0, '10')
                            send(4, 2, req, 10090, 'Partial subscription', '')
                    elif opcode == 2:
                        cancellations.append(parts[2])
                    else:
                        assert opcode == 59, f'Unexpected outbound message {opcode}'
            except asyncio.IncompleteReadError:
                pass
            except Exception as exc:
                errors.append(exc)
            finally:
                writer.close()
                await writer.wait_closed()
                finished.set()

        async with await asyncio.start_server(gateway, '127.0.0.1', 0) as server:
            session = BrokerConnection(quote_seconds=.2, batch_seconds=.2)
            try:
                await session.connect(BrokerEndpoint(port=server.sockets[0].getsockname()[1]))
                assert session.account_status == 'Synchronized', session.detail
                assert session.book.accounts == ('PAPER-A','PAPER-B')
                assert session.book.positions['PAPER-A',2][1] == -2
                assert session.book.balances['All','$LEDGER-CashBalance','GBP'][0] == 0
                assert ('PAPER-B', '$LEDGER-CashBalance', 'GBP') not in session.book.balances
                if compare:
                    batch = await session.market_batch(2, compare=True)
                    assert batch.status == 'Partial', batch.message
                    assert 'permissions' in batch.message
                    assert tuple(quote.contract.con_id for quote in batch.quotes) == (1, 2, 107, 108, 112, 113)
                    stock, option, *_ = batch.quotes
                else:
                    await session.test_market(2)
                    assert session.test_status == 'Test finished', session.test_status
                    stock, option = session.quotes
                assert (stock.mode, option.mode) == (3,4)
                assert option.values['Delta','Model'].value == -.5
                assert '10090' in option.message and session.state == 'Connected'
            finally:
                session.disconnect()
            await asyncio.wait_for(finished.wait(), 2)
            assert not errors
            assert tuple(subscriptions.values()) == ((1, 2, 107, 108, 112, 113) if compare else (1, 2))
            assert cancellations == list(subscriptions)
            prefix = [71, 61, 62, 9, 9]
            if compare:
                prefix.extend([78, 9, 9, 9, 9, 9, 9])
            assert outbound == prefix + [59] + [1] * len(subscriptions) + [2] * len(subscriptions)
    asyncio.run(scenario())

"""Handler contracts for main 5fae671. Telegram and LLM never use the network.

Run: python3 -m pytest test_data/test_handlers.py --without-postgres
Omit --without-postgres to also exercise persistence in an isolated SQL schema.
Regression tests deliberately fail for unresolved production defects.
"""
from datetime import date, datetime, time, timezone
from importlib import reload
from zoneinfo import ZoneInfo
from unittest.mock import AsyncMock, Mock

import pytest
from handlers import availability as ah, callback as ch, message as mh
from meetsync_llm.schemas import LLMResponse, ParseLogData
from services import database, meeting
from services.meeting_search import AvailabilityDataMissingError
from states.availability import Availability
from states.state import Meeting


async def prepare(state):
    await state.update_data(
        participants=['anya_test', 'boris_test'],
        date_start='2026-11-23', date_end='2026-11-23',
        time_start='18:00', time_end='22:00',
    )
    await state.set_state(Meeting.waiting_duration_choice)


def parsed_result(status='success', **kwargs):
    return LLMResponse(status=status, log=ParseLogData(
        input_text='по понедельникам с 18 до 22', user_timezone='Europe/Moscow',
        model_name='test-model', status=status,
    ), **kwargs)


def successful_result():
    return parsed_result(intervals=[dict(day=1, start_time='18:00', end_time='22:00')],
                         summary_ru='Пн 18–22')


def buttons(message):
    return {b.callback_data for row in message.answer.call_args.kwargs['reply_markup'].inline_keyboard for b in row}


@pytest.fixture(autouse=True)
def no_external_calls(monkeypatch):
    # An unexpected dependency call must fail the test instead of reaching real services.
    monkeypatch.setattr(database, 'get_connection', Mock(side_effect=AssertionError('Unexpected DB call')))
    monkeypatch.setattr(ah, 'parse_user_availability', AsyncMock(side_effect=AssertionError('Unexpected LLM call')))


async def search(state, message, duration=60):
    await meeting.validate_and_search(message, state, duration,
                                     initiator_telegram_user_id=message.from_user.id)


async def test_search_serializes_slots_and_passes_context(state, message, frozen, monkeypatch):
    await prepare(state)
    slots = [dict(start=datetime(2026,11,23,15+i,tzinfo=timezone.utc),
                  end=datetime(2026,11,23,16+i,tzinfo=timezone.utc),duration=60) for i in range(6)]
    lookup = AsyncMock(return_value=slots)
    monkeypatch.setattr(meeting, 'find_common_times_async', lookup)
    await search(state, message)
    lookup.assert_awaited_once_with(usernames=['anya_test','boris_test'],
        start_date=date(2026,11,23),end_date=date(2026,11,23),
        start_time=time(18),end_time=time(22),duration=60,
        initiator_telegram_user_id=message.from_user.id,chat_id=message.chat.id)
    assert await state.get_state() == Meeting.choosing_slot.state
    data = await state.get_data()
    assert data['slots'] == [dict(start=s['start'].isoformat(),end=s['end'].isoformat(),duration=60) for s in slots[:5]]
    assert data['duration'] == 60


async def test_cancel_clears_fsm(state, message):
    await prepare(state)
    await mh.cancel(message, state)
    assert await state.get_state() is None
    assert await state.get_data() == {}


async def test_retry_time_after_invalid_input(state, message):
    await state.set_state(Meeting.waiting_custom_time)
    message.text = '25:80-26:00'
    await mh.manual_time(message, state)
    assert await state.get_state() == Meeting.waiting_custom_time.state
    assert 'time_start' not in await state.get_data()
    message.text = '14:00-18:00'
    await mh.manual_time(message, state)
    assert await state.get_state() == Meeting.confirming_time.state
    assert (await state.get_data())['time_period'] == '14:00-18:00'


async def test_valid_manual_time(state, message):
    message.text = '14:00 - 18:00'
    await mh.manual_time(message, state)
    assert await state.get_state() == Meeting.confirming_time.state
    assert (await state.get_data())['time_start'] == '14:00'
    assert (await state.get_data())['time_end'] == '18:00'


async def test_empty_availability_message(state, message, frozen, monkeypatch):
    await prepare(state)
    monkeypatch.setattr(meeting, 'find_common_times_async', AsyncMock(return_value=[]))
    await search(state, message)
    assert buttons(message) == {'notfound:period','notfound:duration','notfound:participants'}
    assert await state.get_state() != Meeting.choosing_slot.state


@pytest.mark.parametrize('handler,expected', [
    (ch.extend_period, Meeting.waiting_date),
    (ch.shorter_duration, Meeting.waiting_duration_choice),
    (ch.edit_participants, Meeting.waiting_participants),
])
async def test_retry_buttons(handler, expected, state, callback):
    await prepare(state)
    await handler(callback, state)
    assert await state.get_state() == expected.state
    callback.answer.assert_awaited_once()


@pytest.mark.parametrize('value',['','abc','0','-10','1441','1.5'])
async def test_invalid_duration_input(value, state, message, monkeypatch):
    lookup = AsyncMock()
    monkeypatch.setattr(mh, 'validate_and_search', lookup)
    await state.set_state(Meeting.waiting_custom_duration)
    message.text = value
    await mh.custom_duration(message, state)
    lookup.assert_not_awaited()
    message.answer.assert_awaited_once()
    assert await state.get_state() == Meeting.waiting_custom_duration.state


async def test_unicode_digit_does_not_crash(state, message, monkeypatch):
    monkeypatch.setattr(mh, 'validate_and_search', AsyncMock())
    message.text = '²'
    await mh.custom_duration(message, state)
    message.answer.assert_awaited_once()
    mh.validate_and_search.assert_not_awaited()


async def test_custom_duration_passes_user_identity(state, message, monkeypatch):
    lookup = AsyncMock()
    monkeypatch.setattr(mh, 'validate_and_search', lookup)
    message.text = '90'
    await mh.custom_duration(message, state)
    lookup.assert_awaited_once_with(message,state,90,initiator_telegram_user_id=message.from_user.id)


async def test_callback_duration_uses_clicking_user(state, callback, monkeypatch):
    from types import SimpleNamespace
    lookup = AsyncMock()
    monkeypatch.setattr(ch, 'validate_and_search', lookup)
    callback.message.from_user = SimpleNamespace(id=999, is_bot=True)
    callback.data = 'duration:60'
    await ch.choose_duration(callback, state)
    lookup.assert_awaited_once_with(callback.message,state,60,initiator_telegram_user_id=callback.from_user.id)


async def test_overnight_confirmation(state, message):
    await state.set_state(Meeting.waiting_custom_time)
    message.text = '22:00-02:00'
    await mh.manual_time(message, state)
    assert await state.get_state() == Meeting.confirming_time.state
    data = await state.get_data()
    assert (data['time_start'],data['time_end']) == ('22:00','02:00')


async def test_missing_availability_is_not_no_overlap(state, message, frozen, monkeypatch):
    await prepare(state)
    monkeypatch.setattr(meeting, 'find_common_times_async', AsyncMock(side_effect=AvailabilityDataMissingError(['egor_test'])))
    await search(state, message)
    text = message.answer.call_args.args[0]
    assert '@egor_test' in text and 'доступност' in text
    assert await state.get_state() != Meeting.choosing_slot.state


async def test_access_denied_message(state, message, frozen, monkeypatch):
    await prepare(state)
    monkeypatch.setattr(meeting, 'find_common_times_async', AsyncMock(side_effect=PermissionError('Нет разрешения')))
    await search(state, message)
    assert 'Нет доступа' in message.answer.call_args.args[0]
    assert 'slots' not in await state.get_data()


async def test_participant_deduplication(state, message, monkeypatch):
    lookup = Mock(return_value={'anya_test','boris_test'})
    monkeypatch.setattr(mh, 'get_existing_usernames', lookup)
    message.text = '@Anya_Test, anya_test; Boris_Test'
    await mh.save_participants(message, state)
    lookup.assert_called_once_with(['anya_test','boris_test'])
    assert (await state.get_data())['participants'] == ['anya_test','boris_test']
    assert await state.get_state() == Meeting.waiting_date.state


@pytest.mark.parametrize('value',['anya','@bad-name','Иван Иванов','',None])
async def test_invalid_username_keeps_input_state(value, state, message, monkeypatch):
    lookup = Mock()
    monkeypatch.setattr(mh, 'get_existing_usernames', lookup)
    await state.set_state(Meeting.waiting_participants)
    message.text = value
    await mh.save_participants(message, state)
    lookup.assert_not_called()
    assert await state.get_state() == Meeting.waiting_participants.state
    assert 'participants' not in await state.get_data()


async def test_unknown_participant_can_be_corrected(state, message, monkeypatch):
    lookup = Mock(side_effect=[{'anya_test'}, {'anya_test','boris_test'}])
    monkeypatch.setattr(mh, 'get_existing_usernames', lookup)
    await state.set_state(Meeting.waiting_participants)
    message.text = '@anya_test, @missing_user'
    await mh.save_participants(message, state)
    assert '@missing_user' in message.answer.call_args.args[0]
    assert await state.get_state() == Meeting.waiting_participants.state
    message.text = '@anya_test, @boris_test'
    await mh.save_participants(message, state)
    assert await state.get_state() == Meeting.waiting_date.state


async def test_llm_preview_then_confirm(state, message, callback, monkeypatch):
    result = successful_result()
    parser = AsyncMock(return_value=result)
    save = Mock()
    monkeypatch.setattr(ah, 'parse_user_availability', parser)
    monkeypatch.setattr(ah, 'save_availability', save)
    message.text = result.log.input_text
    await state.set_state(Availability.waiting_text)
    await ah.process_availability_text(message, state)
    parser.assert_awaited_once_with(text=message.text,timezone='Europe/Moscow',history=[])
    assert await state.get_state() == Availability.confirming.state
    assert (await state.get_data())['availability_intervals'] == [s.model_dump() for s in result.intervals]
    save.assert_not_called()
    callback.data = 'avail:confirm'
    await ah.confirm_availability(callback, state)
    save.assert_called_once_with(telegram_user_id=message.from_user.id,username=message.from_user.username,
        recurring_slots=[s.model_dump() for s in result.intervals],exceptions=[],timezone='Europe/Moscow')
    assert await state.get_state() is None
    assert await state.get_data() == {}


async def test_ambiguous_llm_input_requests_clarification(state, message, monkeypatch):
    result = parsed_result('needs_clarification',clarification_message='Укажи день и время')
    parser = AsyncMock(return_value=result)
    monkeypatch.setattr(ah, 'parse_user_availability', parser)
    await state.set_state(Availability.waiting_text)
    message.text = 'потом'
    await ah.process_availability_text(message, state)
    assert await state.get_state() == Availability.waiting_text.state
    data = await state.get_data()
    assert 'availability_intervals' not in data
    assert data['llm_history'] == [{'role':'user','content':'потом'},
                                  {'role':'assistant','content':'Укажи день и время'}]
    assert message.answer.call_args.args[0] == 'Укажи день и время'
    message.text = 'по понедельникам с 18 до 22'
    parser.return_value = successful_result()
    await ah.process_availability_text(message, state)
    assert parser.call_args.kwargs['history'] == data['llm_history']
    assert await state.get_state() == Availability.confirming.state


async def test_change_availability_discards_unconfirmed_data(state, callback):
    await state.update_data(availability_intervals=[{'day':1}],llm_history=[{'role':'user','content':'old'}])
    await state.set_state(Availability.confirming)
    await ah.change_availability(callback, state)
    assert await state.get_state() == Availability.waiting_text.state
    assert await state.get_data() == {}


async def test_save_failure_preserves_data_for_retry(state, callback, monkeypatch):
    data = dict(availability_intervals=[s.model_dump() for s in successful_result().intervals])
    await state.update_data(**data)
    await state.set_state(Availability.confirming)
    save = Mock(side_effect=[RuntimeError('test database unavailable'),None])
    monkeypatch.setattr(ah, 'save_availability', save)
    await ah.confirm_availability(callback, state)
    assert await state.get_state() == Availability.confirming.state
    assert await state.get_data() == data
    await ah.confirm_availability(callback, state)
    assert await state.get_state() is None


async def test_llm_failure_enters_fallback(state, message, monkeypatch):
    monkeypatch.setattr(ah, 'parse_user_availability', AsyncMock(side_effect=TimeoutError()))
    await state.set_state(Availability.waiting_text)
    message.text = 'по понедельникам с 18 до 22'
    await ah.process_availability_text(message, state)
    assert await state.get_state() == Availability.waiting_manual.state
    assert 'availability_intervals' not in await state.get_data()


async def test_stale_slot_rejected(state, callback, frozen):
    # Aware timestamps ensure this tests age, not rejection of missing timezone.
    await state.update_data(slots=[dict(start='2026-11-11T10:00:00+03:00',end='2026-11-11T11:00:00+03:00')])
    await state.set_state(Meeting.choosing_slot)
    callback.data = 'slot:0'
    await ch.choose_slot(callback, state)
    assert await state.get_state() != Meeting.confirming_invitation.state
    assert 'selected_slot' not in await state.get_data()


async def test_past_search_results_are_not_offered(state, message, frozen, monkeypatch):
    await prepare(state)
    monkeypatch.setattr(meeting, 'find_common_times_async', AsyncMock(return_value=[dict(
        start=datetime(2026,11,11,10,tzinfo=timezone.utc),end=datetime(2026,11,11,11,tzinfo=timezone.utc))]))
    await search(state, message)
    assert 'slots' not in await state.get_data()
    assert 'notfound:period' in buttons(message)


@pytest.mark.parametrize('value',['15:00-15:00','25:00-26:00','hello'])
def test_invalid_time(value):
    with pytest.raises(ValueError):
        meeting.parse_time_period(value)


def test_reversed_dates(frozen):
    valid, error = meeting.validate_date_period(date(2026,11,20),date(2026,11,13))
    assert valid is False
    assert error


async def test_invalid_manual_date_does_not_crash(state, message):
    await state.set_state(Meeting.waiting_date)
    message.text = 'не дата'
    await mh.manual_date(message, state)
    assert await state.get_state() == Meeting.waiting_date.state
    message.answer.assert_awaited_once()


async def test_valid_manual_date(state, message, frozen):
    message.text = '23.11-24.11'
    await mh.manual_date(message, state)
    assert await state.get_state() == Meeting.confirming_date.state
    assert (await state.get_data())['date_start'] == '2026-11-23'


def test_leap_day(monkeypatch):
    class LeapYear(date):
        @classmethod
        def today(cls): return cls(2028,1,1)
    monkeypatch.setattr(meeting, 'date', LeapYear)
    assert meeting.parse_date_period('29.02') == (date(2028,2,29),date(2028,2,29))


@pytest.mark.parametrize('status,label',[('proposed','Ожидает подтверждения'),('confirmed','Подтверждена')])
async def test_view_planned_meetings(status, label, state, message, monkeypatch):
    lookup = Mock(return_value=[dict(meeting_id=12,start_datetime=datetime(2026,12,2,15,tzinfo=timezone.utc),
        organizer_username='organizer',status=status,duration_minutes=60,participants='@anya_test, @boris_test')])
    monkeypatch.setattr(mh, 'get_user_meetings', lookup)
    await prepare(state)
    await mh.show_planned_meetings(message, state)
    lookup.assert_called_once_with(message.from_user.id)
    text = message.answer.call_args.args[0]
    for fragment in ['№12','02.12.2026','60 мин.','@organizer','@boris_test',label]:
        assert fragment in text
    assert await state.get_state() is None


@pytest.mark.parametrize('error',[False,True])
async def test_empty_or_unavailable_meeting_list(error, state, message, monkeypatch):
    lookup = Mock(side_effect=RuntimeError('DB unavailable')) if error else Mock(return_value=[])
    monkeypatch.setattr(mh, 'get_user_meetings', lookup)
    await mh.show_planned_meetings(message, state)
    assert ('Не удалось загрузить' if error else 'Запланированных встреч нет') in message.answer.call_args.args[0]


@pytest.mark.parametrize('accepted,status,notice',[(True,'confirmed','Все участники приняли'),(False,'cancelled','отклонил')])
async def test_invitation_response_notifies_organizer(accepted, status, notice, callback, monkeypatch):
    save = Mock(return_value=dict(updated=True,status=status,creator_telegram_id=987))
    monkeypatch.setattr(ch, 'respond_to_meeting_invitation', save)
    callback.data = 'meeting:accept:12' if accepted else 'meeting:decline:12'
    await (ch.accept_meeting if accepted else ch.decline_meeting)(callback)
    save.assert_called_once_with(12,callback.from_user.id,accepted)
    callback.message.edit_reply_markup.assert_awaited_once_with(reply_markup=None)
    assert callback.bot.send_message.call_args.args[0] == 987
    assert notice in callback.bot.send_message.call_args.args[1]


async def test_repeated_invitation_response_does_not_notify(callback, monkeypatch):
    monkeypatch.setattr(ch, 'respond_to_meeting_invitation', Mock(return_value={'updated':False}))
    callback.data = 'meeting:accept:12'
    await ch.accept_meeting(callback)
    assert callback.answer.call_args.kwargs['show_alert'] is True
    callback.bot.send_message.assert_not_awaited()


@pytest.mark.parametrize('active_state', [None,*Meeting.__all_states__,*Availability.__all_states__],
                         ids=lambda s: s.state if s else 'idle')
async def test_cancel_through_real_router_order(active_state, monkeypatch):
    from aiogram import Bot, Dispatcher
    from aiogram.types import Update, Message, Chat, User, MessageEntity
    from aiogram.fsm.storage.base import StorageKey
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.memory import MemoryStorage
    # New routers each time: aiogram forbids attaching one router to two dispatchers.
    for module in (ah,mh,ch):
        reload(module)
    parser = AsyncMock(side_effect=AssertionError('Cancel must not invoke LLM'))
    monkeypatch.setattr(ah,'parse_user_availability',parser)
    storage = MemoryStorage()
    dp = Dispatcher(storage=storage)
    dp.include_routers(ah.router,mh.router,ch.router)
    bot = Bot(token='123456:TEST_ONLY_NO_NETWORK')
    transport = AsyncMock(return_value=True)
    monkeypatch.setattr(bot.session,'make_request',transport)
    ctx = FSMContext(storage,StorageKey(bot_id=bot.id,chat_id=1,user_id=1))
    await ctx.set_state(active_state)
    await ctx.update_data(temporary='must disappear')
    update = Update(update_id=1,message=Message(message_id=1,date=datetime(2026,11,12,tzinfo=timezone.utc),
        chat=Chat(id=1,type='private'),from_user=User(id=1,is_bot=False,first_name='Test'),text='/cancel',
        entities=[MessageEntity(type='bot_command',offset=0,length=7)]))
    try:
        await dp.feed_update(bot,update)
        assert await ctx.get_state() is None
        assert await ctx.get_data() == {}
        parser.assert_not_awaited()
        transport.assert_awaited_once()
    finally:
        await storage.close()
        await bot.session.close()


# PostgreSQL integration: self-contained fixtures; no missing Excel file needed.
@pytest.fixture
def handler_db(db, monkeypatch):
    from contextlib import contextmanager
    @contextmanager
    def connection():
        yield db
        db.commit()
    monkeypatch.setattr(database,'get_connection',connection)
    return db


async def test_bot_uses_database_search(handler_db, frozen, message, state):
    for telegram_id, username in [(message.from_user.id,'anya_test'),(123456789,'boris_test')]:
        database.save_availability(telegram_id,username,[dict(day=1,start_time='18:00',end_time='22:00')],timezone='Europe/Moscow')
    await prepare(state)
    await search(state, message)
    assert await state.get_state() == Meeting.choosing_slot.state
    slots = (await state.get_data())['slots']
    assert slots
    for slot in slots:
        start, end = map(datetime.fromisoformat,(slot['start'],slot['end']))
        assert start.tzinfo is not None
        assert (end-start).total_seconds() == 3600
        assert start.astimezone(ZoneInfo('Europe/Moscow')).hour >= 18


async def test_llm_to_fsm_to_db(handler_db, state, message, callback, monkeypatch):
    monkeypatch.setattr(ah,'parse_user_availability',AsyncMock(return_value=successful_result()))
    message.text = 'по понедельникам с 18 до 22'
    await state.set_state(Availability.waiting_text)
    await ah.process_availability_text(message,state)
    assert await state.get_state() == Availability.confirming.state
    await ah.confirm_availability(callback,state)
    assert await state.get_state() is None
    assert database.get_user_intervals(message.from_user.id) == [dict(day=1,start_time='18:00:00',end_time='22:00:00')]


async def test_missing_availability_database_message(handler_db, state, message, frozen):
    database.save_availability(message.from_user.id,'anya_test',
        [dict(day=1,start_time='18:00',end_time='22:00')],timezone='Europe/Moscow')
    handler_db.execute("INSERT INTO users (telegram_user_id,telegram_username) VALUES (%s,%s)",
                       (123456789,'egor_test'))
    handler_db.commit()
    await prepare(state)
    await state.update_data(participants=['anya_test','egor_test'])
    await search(state,message)
    text = message.answer.call_args.args[0]
    assert '@egor_test' in text and 'доступност' in text
    assert 'slots' not in await state.get_data()


async def test_llm_exception_is_serialized_for_save(state, message, callback, monkeypatch):
    result = parsed_result(exceptions=[dict(is_free=False,
        start_datetime='2026-12-02T23:00:00+03:00',end_datetime='2026-12-03T01:00:00+03:00')])
    monkeypatch.setattr(ah,'parse_user_availability',AsyncMock(return_value=result))
    save = Mock()
    monkeypatch.setattr(ah,'save_availability',save)
    await state.set_state(Availability.waiting_text)
    message.text = 'Занят со 2 декабря 23:00 до 3 декабря 01:00'
    await ah.process_availability_text(message,state)
    assert await state.get_state() == Availability.confirming.state
    save.assert_not_called()
    await ah.confirm_availability(callback,state)
    assert save.call_args.kwargs['exceptions'] == [s.model_dump(mode='json') for s in result.exceptions]
    assert save.call_args.kwargs['recurring_slots'] == []


async def test_short_window_returns_retry_actions(state, message, frozen, monkeypatch):
    # The current UX uses general notfound actions, not the old fix:* keyboard.
    await prepare(state)
    await state.update_data(time_start='14:00',time_end='15:00')
    lookup = AsyncMock(return_value=[])
    monkeypatch.setattr(meeting,'find_common_times_async',lookup)
    await search(state,message,120)
    assert lookup.call_args.kwargs['duration'] == 120
    assert {'notfound:period','notfound:duration','notfound:participants'} <= buttons(message)
    assert 'slots' not in await state.get_data()

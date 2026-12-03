"""Synthetic fixtures only: never commit real rosters or employee IDs."""
import re

import pytest

import crew_calendar_main as calendar
import clean_ics_people as cleaner


HEADER = '12月02日 周三'


def flight(number='9C1001X', time='10:00-12:00', people='测试甲(R)测试乙'):
    return f'{number}\nB1234\nA320\n上海浦东沈阳桃仙 {time}\n机长\n{people}'


def day(cards):
    return [{'day_header': HEADER, 'cards': cards,
             'day_block': calendar.build_day_block_from_detail_cards(HEADER, cards)}]


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    calendar.rebuild_airport_indexes()


@pytest.mark.parametrize('suffix', ['', 'X', 'Y', 'Z'])
def test_original_task_type_not_flight_structure_or_suffix(suffix):
    text = flight('9C1001'+suffix)
    cards = [{'text': text, 'source_kind': 'positioning', 'people_nodes': ['测试甲(R)', '测试乙']}]
    item, = calendar.prepare_items(day(cards), 2026)
    assert item['task_type'] == '置位'
    assert calendar.task_bucket(item['task_type']) == 'positioning'
    cards[0]['source_kind'] = 'flight'
    assert calendar.prepare_items(day(cards), 2026)[0]['task_type'] == '航班'


def test_untyped_flight_like_card_is_not_proof_of_flight_duty():
    assert calendar.classify_card_kind(flight()+'\n航班动态') == 'generic'


def test_multi_segment_keeps_each_original_type_and_never_borrows_people():
    cards = [
        {'text': flight(), 'source_kind': 'flight', 'people_nodes': ['测试甲(R)', '测试乙']},
        {'text': flight('9C1002Y','13:00-15:00',''), 'source_kind': 'positioning', 'people_nodes': []},
        {'text': '理论课\n16:00-17:00\n学员\n测试丙', 'source_kind': 'training', 'people_nodes': ['测试丙']},
    ]
    items = calendar.prepare_items(day(cards), 2026)
    assert [(i['flight_no'], i['task_type']) for i in items] == [('9C1001X','航班'),('9C1002Y','置位'),('','训练')]
    assert items[0]['people_lines'] == ['测试甲(R)', '测试乙']
    assert items[1]['people_lines'] == []
    assert items[2]['people_lines'] == ['测试丙']


def test_ambiguous_same_time_summaries_cannot_override_other_tasks():
    cards = [{'text':'置位 10:00-12:00'}, {'text':'摆渡 10:00-12:00'}]
    assert calendar.build_summary_kind_by_time(cards, HEADER) == {}


def test_source_record_matches_exact_date_flight_and_times_not_position():
    card = {'text': flight(), 'people_nodes': ['测试甲(R)', '测试乙']}
    task = {'typeName':'置位', 'startDate':'2026-12-02 10:00', 'endDate':'2026-12-02 12:00',
            'info':{'flight':{'flightno':'9C1001X','flyers':[{'userName':'测试甲'}],
                             'stewards':[], 'follows':[{'userName':'测试乙'}]}}}
    result = calendar.bind_card_task_source(card, [task], HEADER)
    assert result['source_kind'] == 'positioning'
    assert result['source_people'] == ['测试甲(R)', '测试乙']
    task['startDate'] = '2026-12-01 10:00'
    assert 'source_kind' not in calendar.bind_card_task_source(card, [task], HEADER)


def test_ambiguous_structured_task_does_not_borrow_any_person():
    source = {'typeName':'置位', 'startDate':'2026-12-02 10:00','endDate':'2026-12-02 12:00',
              'info':{'flight':{'flightno':'9C1001X', 'flyers':[{'userName':'测试丙'}]}}}
    result = calendar.bind_card_task_source({'text':flight()}, [source, source], HEADER)
    assert 'source_people' not in result


def test_structured_training_dictionary_preserves_all_people():
    names = ['测试'+x for x in '甲乙丙丁戊己庚辛壬癸']
    task = {'typeName':'训练','startDate':'2026-12-02 10:00','endDate':'2026-12-02 12:00',
            'info':{'schedule':{'typeName':'理论课'}, 'trainees':{str(i):{'empname':n} for i,n in enumerate(names)},
                    'teachers':{'teacher':{'empname':'教员甲'}},'inspectors':{}}}
    card = calendar.bind_card_task_source({'text':'理论课\n10:00-12:00'}, [task], HEADER)
    item, = calendar.prepare_items(day([card]), 2026)
    assert item['people_lines'] == names+['教员甲']


@pytest.mark.parametrize('text', [
    '测试甲测试乙测试丙测试丁测试戊测试己测试庚测试辛',
    '测试甲(R)测试乙测试丙测试丁测试戊测试己',
    '测试甲(R)John Smith(B)测试乙测试丙测试丁测试戊测试己',
    '测试甲(R)、测试乙测试丙测试丁测试戊测试己测试庚测试辛、测试壬',
])
def test_text_extraction_and_secondary_cleaning_preserve_all_source_characters(text):
    def content(x):
        return re.sub(r'[\s、，,;；/]+','', ''.join(x))
    parsed = calendar.parse_mixed_people_line_flight(text)
    assert content(parsed) == content([text])
    assert content(cleaner.clean_people_list(parsed)) == content(parsed)


def test_cleaner_preserves_original_order_and_unrecognized_remainder():
    source = ['测试甲(R)John Smith(B)测试乙测试丙测试丁测试戊测试己测试庚测试辛']
    cleaned = cleaner.clean_people_list(source)
    assert ''.join(cleaned) == source[0]


def test_training_people_before_a_remark_are_not_lost_by_tail_scan():
    text = '理论课\n10:00-12:00\n学员\n测试甲测试乙测试丙测试丁测试戊测试己测试庚\n教员\n测试辛\n备注：携带学习资料'
    item = calendar.parse_generic_card(text, HEADER, 2026, text, 'training')
    assert '测试甲测试乙测试丙测试丁测试戊测试己测试庚' in ''.join(item['people_lines'])
    assert '测试辛' in ''.join(item['people_lines'])
    assert '备注' not in ''.join(item['people_lines'])


def test_description_cleaner_preserves_long_people_and_existing_alarm():
    names = '测试甲测试乙测试丙测试丁测试戊测试己测试庚测试辛'
    desc = f'航班：9C1001\n\n人员名单：\n• {names}\n\n版本：synthetic'
    assert names in cleaner.clean_description(desc, False)


def test_partial_structured_people_cannot_erase_additional_dom_people():
    task = {'typeName':'航班','startDate':'2026-12-02 10:00','endDate':'2026-12-02 12:00',
            'info':{'flight':{'flightno':'9C1001X','flyers':[{'userName':'测试甲'}]}}}
    card = calendar.bind_card_task_source({'text':flight(),'people_nodes':['测试甲(R)','测试乙','José']},[task],HEADER)
    assert card['source_people'] == ['测试甲(R)','测试乙','José']


def test_person_section_label_link_is_not_a_person():
    task={'typeName':'置位','startDate':'2026-12-02 10:00','endDate':'2026-12-02 12:00',
          'info':{'flight':{'flightno':'9C1001X','flyers':[{'userName':'测试甲'}]}}}
    card=calendar.bind_card_task_source({'text':flight(),'people_nodes':['随机人员','测试甲(R)']},[task],HEADER)
    assert card['source_people']==['测试甲(R)']


def test_summary_binding_requires_one_detail_and_preserves_normal_flight():
    cards = [{'text':'置位 10:00-12:00'}, {'text':flight()}, {'text':flight('9C1002')}]
    assert calendar.build_summary_kind_by_time(cards,HEADER) == {}
    cards = [{'text':'航班 10:00-12:00'}, {'text':flight()}]
    item, = calendar.prepare_items(day(cards),2026)
    assert item['task_type']=='航班'
    cards[0]['text']='置位 10:00-12:00'
    item, = calendar.prepare_items(day(cards),2026)
    assert item['task_type']=='置位'  # no second, ghost summary task


def test_unmarked_multi_segment_uses_its_matching_card_people():
    cards=[{'text':flight(people='测试甲(R)'),'source_kind':'flight'},
           {'text':flight('9C1002','13:00-15:00','测试乙(B)'),'source_kind':'positioning'}]
    block=HEADER+'\n'+'\n'.join(c['text'] for c in cards)
    items=calendar.prepare_items([{'day_header':HEADER,'cards':cards,'day_block':block}],2026)
    assert [x['people_lines'] for x in items]==[['测试甲(R)'],['测试乙(B)']]


def test_structured_names_survive_into_actual_ics_not_only_intermediate_items():
    card={'text':flight(),'source_kind':'flight','source_people':['JOHN(R)','Jane Doe','José']}
    item,=calendar.prepare_items(day([card]),2026)
    result=cleaner.rebuild_event(calendar.build_vevent(item))
    desc=cleaner.unescape_ics_text(cleaner.first_description_value(result))
    assert '• JOHN(R)' in desc and '• Jane Doe' in desc and '• José' in desc


def test_classification_correction_keeps_existing_uid_and_other_history():
    card={'text':flight(),'source_kind':'flight'}
    original,=calendar.prepare_items(day([card]),2026)
    original_block=calendar.build_vevent(original)
    uid=calendar.extract_uid_from_vevent(original_block)
    calendar.write_calendar_from_vevents('crew_schedule.ics',[original_block])
    card['source_kind']='positioning'
    corrected,=calendar.prepare_items(day([card]),2026)
    assert calendar.extract_uid_from_vevent(calendar.build_vevent(corrected))==uid


def test_unknown_kind_preserves_last_good_date_instead_of_reclassifying_other():
    card={'text':flight()}
    item,=calendar.prepare_items(day([card]),2026)
    admitted,protected=calendar.exclude_dates_protected_by_last_good_route([item])
    assert admitted==[] and protected=={'20261202'}


@pytest.mark.parametrize('name',['José','阿卜杜·测试','Zoe Smith'])
def test_explicit_training_people_section_does_not_drop_or_split_unfamiliar_name(name):
    text=f'理论课\n10:00-12:00\n学员\n{name}\n备注：携带资料'
    item=calendar.parse_generic_card(text,HEADER,2026,text,'training')
    assert item['people_lines']==[name]


@pytest.mark.parametrize('name',['JOHN(R)','José'])
def test_flight_person_section_preserves_unfamiliar_single_word_name(name):
    assert calendar.extract_people_lines_flight(flight(people=name))==[name]


def test_unlabeled_multiword_name_is_not_split_on_its_internal_space():
    assert calendar.parse_people_line_conservatively('Zoe Smith') == ('split',['Zoe Smith'])

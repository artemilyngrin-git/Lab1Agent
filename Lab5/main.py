import argparse
import logging

import config
from agents_dispatcher import AgentsDispatcher
from entities.courier_entity import CourierEntity
from entities.order_entity import OrderEntity
from scene import Scene
from utils.excel_utils import get_excel_data
from utils.output_utils import save_schedule

DATA_FILE = 'Исходные данные_конфликт.xlsx'
SCHEDULE_FILE = 'Расписание.txt'


def run(data_file, schedule_file, conflicts=True, multi=False, consent=False, recursive=False):
    """Один прогон планирования. Возвращает сцену (для проверки результатов)."""
    if multi and recursive:
        raise ValueError('Режимы multi и recursive не совмещаются: для отката нескольких '
                         'уже переехавших заказов нужна отмена бронирований')
    # Критерии и веса читаются из листа «Критерии» файла с исходными данными
    config.load_weights_from_excel(data_file)
    config.set_conflict_options(enabled=conflicts, multi=multi, consent=consent,
                                recursive=recursive)

    scene = Scene()
    dispatcher = AgentsDispatcher(scene)

    couriers = get_excel_data(data_file, 'Курьеры')
    orders = get_excel_data(data_file, 'Заказы')
    for row in couriers:
        dispatcher.add_entity(CourierEntity({}, row, scene))
    for row in orders:
        dispatcher.add_entity(OrderEntity({}, row, scene))

    save_schedule(scene, schedule_file)
    dispatcher.actor_system.shutdown()
    return scene


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='ЛР-5. Выявление и разрешение конфликтов')
    parser.add_argument('--data', default=DATA_FILE)
    parser.add_argument('--out', default=SCHEDULE_FILE)
    parser.add_argument('--no-conflicts', action='store_true', help='прогон без разбора конфликтов')
    parser.add_argument('--multi', action='store_true', help='задание 1: несколько заказов')
    parser.add_argument('--consent', action='store_true', help='задание 2: запрос согласия')
    parser.add_argument('--recursive', action='store_true', help='задание 3: рекурсивные переговоры')
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format='%(levelname)-8s %(message)s')
    run(args.data, args.out, conflicts=not args.no_conflicts, multi=args.multi,
        consent=args.consent, recursive=args.recursive)

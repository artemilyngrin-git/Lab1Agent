import copy
import logging
import typing
from collections import defaultdict

import config
from agent_base import AgentBase
from entities.order_entity import OrderEntity
from message import Message, MessageType
from point import Point

EPS = 1e-6


class CourierAgent(AgentBase):

    def __init__(self):
        super().__init__()
        self.name = 'Агент курьера'
        # очередь вытесненных заказов, которых ещё не уведомили (задание 1)
        self.removal_queue: typing.List[OrderEntity] = []
        # транзакция вытеснения, ожидающая согласия вытесняемых (задания 2 и 3)
        self.transaction: typing.Optional[dict] = None
        self.subscribe(MessageType.PRICE_REQUEST, self.handle_price_request)
        self.subscribe(MessageType.PLANNING_REQUEST, self.handle_planning_request)
        self.subscribe(MessageType.REPLAN_DONE, self.handle_replan_done)
        self.subscribe(MessageType.CONSENT_RESPONSE, self.handle_consent_response)
        self.subscribe(MessageType.ALTERNATIVES_REQUEST, self.handle_alternatives_request)

    def handle_price_request(self, message, sender):
        order = message.msg_body
        variants = self.__get_params(order)
        if not variants:
            logging.info(f'{self} не может везти {order}')
        self.send(sender, Message(MessageType.PRICE_RESPONSE, variants))

    # step№2
    def __get_params(self, order: OrderEntity, allow_conflict: bool = True) -> typing.List:
        if order.weight > self.entity.max_mass:
            return []
        if order.volume > self.entity.max_volume:
            return []

        p1 = order.point_from
        last_point: Point = self.entity.get_last_point()
        distance_to_order = last_point.get_distance_to_other(p1)
        p2 = order.point_to
        distance_with_order = p1.get_distance_to_other(p2)
        time_to_order = distance_to_order / self.entity.velocity
        time_with_order = distance_with_order / self.entity.velocity
        duration = time_to_order + time_with_order
        price = duration * self.entity.rate

        last_time = self.entity.get_last_time()
        params = []

        # Вариант 1: asap - выезжаем сразу, как освободились (план «в хвост» расписания)
        asap_time_from = last_time
        params.append(self.__make_variant(order, 'asap', asap_time_from, time_to_order,
                                          duration, price))

        # Вариант 2: jit - заберём груз ровно в желаемое время получения
        # step№6
        jit_time_from = order.time_from - time_to_order
        if jit_time_from > asap_time_from + EPS:
            params.append(self.__make_variant(order, 'jit', jit_time_from, time_to_order,
                                              duration, price))

        # Вариант 3: jit_delivery - доставим ровно к желаемому времени доставки
        # смр 1
        jit_delivery_time_from = order.time_to - duration
        if (jit_delivery_time_from > asap_time_from + EPS
                and abs(jit_delivery_time_from - jit_time_from) > EPS):
            params.append(self.__make_variant(order, 'jit_delivery', jit_delivery_time_from,
                                              time_to_order, duration, price))

        # ЛР-5, шаги 2-4: вариант с вытеснением ранее принятого заказа
        if allow_conflict and config.get_conflict_options()['enabled']:
            jit_time_to = jit_time_from + time_to_order + time_with_order
            if jit_time_from > 0:
                conflict_variant = self.__get_conflict_variant(
                    order, p1, time_with_order, jit_time_from, jit_time_to)
                if conflict_variant:
                    params.append(conflict_variant)
        return params

    def __make_variant(self, order, name, time_from, time_to_order, duration, price) -> dict:
        return {'courier': self.entity, 'time_from': time_from,
                'pickup_time': time_from + time_to_order,
                'time_to': time_from + duration, 'price': price,
                'order': order, 'variant_name': name}

    # ЛР-5, шаги 2-4
    def __get_conflict_variant(self, order: OrderEntity, p1: Point, time_with_order: float,
                               jit_time_from: float, jit_time_to: float) -> typing.Optional[dict]:
        multi = config.get_conflict_options()['multi']

        # Шаг 2. Поиск записей, мешающих желаемому размещению
        conflicted_records = self.entity.get_conflicts(jit_time_from, jit_time_to)
        logging.info(f'{self} - {self.__records_text(conflicted_records)}')
        conflicted_orders = set([rec.order for rec in conflicted_records])
        if not conflicted_orders:
            return None

        # Шаг 3. Сводка по конфликтующим заказам: начало, конец, суммарная стоимость
        conflicted_tasks = self.__summarize(conflicted_orders)
        for task, info in sorted(conflicted_tasks.items(), key=lambda kv: kv[0].number):
            logging.info(f'{self} - конфликтует {task}: начало {info["start"]:.2f}, '
                         f'конец {info["end"]:.2f}, стоимость {info["cost"]:.2f}')

        # Шаг 4. Формирование варианта с вытеснением
        if multi:
            displaced = self.__expand_displaced(order, conflicted_orders, p1, time_with_order)
            if displaced is None:
                return None
        else:
            # Для простоты рассматривается один, самый дешёвый, конфликтующий заказ
            poss_removing_orders = [_order for _order in conflicted_orders
                                    if _order.price < order.price]
            if not poss_removing_orders:
                logging.info(f'{self} не смог найти более дешевые заказы '
                             f'по сравнению с {order}')
                return None
            cheapest_order = min(poss_removing_orders, key=lambda x: x.price)
            logging.info(f'{self} - выбран для вытеснения более дешёвый заказ {cheapest_order} '
                         f'(цена {cheapest_order.price:g} < {order.price:g})')
            displaced = [cheapest_order]

        start_time, start_point = self.__displaced_start(displaced)
        conflicted_distance_to_order = start_point.get_distance_to_other(p1)
        conflicted_time_to_order = conflicted_distance_to_order / self.entity.velocity
        conflicted_finish = start_time + conflicted_time_to_order + time_with_order

        # Вариант не должен задевать другие заказы
        new_conflicts = self.entity.get_conflicts(start_time, conflicted_finish)
        other_order_conflicts = [_rec for _rec in new_conflicts if _rec.order not in displaced]
        if other_order_conflicts:
            logging.info(f'{self} - вариант с вытеснением {displaced} задел бы другие заказы')
            return None
        # После вытесняемых заказов в расписании не должно оставаться записей: иначе
        # новая запись не встанет на их место, не нарушив порядок расписания
        if any(rec.start_time >= start_time - EPS for rec in self.entity.schedule
               if rec.order not in displaced):
            logging.info(f'{self} - за вытесняемым заказом {displaced} есть другие записи')
            return None

        conflicted_price = ((conflicted_time_to_order + time_with_order) * self.entity.rate)
        return {'courier': self.entity, 'time_from': start_time,
                'pickup_time': start_time + conflicted_time_to_order,
                'time_to': conflicted_finish, 'price': conflicted_price,
                'order': order, 'variant_name': 'conflict',
                'displaced_orders': list(displaced)}

    def __summarize(self, conflicted_orders) -> dict:
        all_conflicted_records = []
        for _order in conflicted_orders:
            all_conflicted_records.extend(self.entity.get_all_order_records(_order))
        conflicted_tasks = defaultdict(dict)
        for rec in all_conflicted_records:
            task = rec.order
            min_start = rec.start_time
            max_end = rec.end_time
            sum_cost = rec.cost
            if task in conflicted_tasks:
                min_start = min(conflicted_tasks[task].get('start'), min_start)
                max_end = max(conflicted_tasks[task].get('end'), max_end)
                sum_cost = conflicted_tasks[task].get('cost', 0) + sum_cost
            conflicted_tasks[task] = {'start': min_start, 'end': max_end, 'cost': sum_cost}
        return conflicted_tasks

    def __displaced_start(self, displaced):
        """Время и точка начала самой ранней записи среди вытесняемых заказов"""
        # Ожидаем, что первая запись заказа - это движение за грузом
        first_records = [self.entity.get_all_order_records(_o)[0] for _o in displaced]
        start_record = min(first_records, key=lambda r: r.start_time)
        return start_record.start_time, start_record.point_from

    def __expand_displaced(self, order, conflicted_orders, p1, time_with_order):
        """Задание 1: набор вытесняемых заказов. Все они должны быть дешевле нового;
        набор расширяется, пока новый интервал задевает ещё чьи-то записи."""
        displaced = set(conflicted_orders)
        while True:
            more_expensive = [_o for _o in displaced if _o.price >= order.price]
            if more_expensive:
                logging.info(f'{self} - вытеснение {order} невозможно: {more_expensive} '
                             f'не дешевле нового заказа')
                return None
            start_time, start_point = self.__displaced_start(displaced)
            finish = (start_time + start_point.get_distance_to_other(p1) / self.entity.velocity
                      + time_with_order)
            extra = set(rec.order for rec in self.entity.get_conflicts(start_time, finish))
            # Заказы, стоящие в расписании позже вытесняемых, тоже приходится вытеснить:
            # их записи рассчитаны от точки, в которой курьер окажется уже по-другому
            tail = set(rec.order for rec in self.entity.schedule
                       if rec.start_time >= start_time - EPS)
            extra |= tail
            if extra <= displaced:
                break
            logging.info(f'{self} - вместе с вытесняемыми приходится вытеснить: '
                         f'{sorted(extra - displaced, key=lambda o: o.number)}')
            displaced |= extra
        # Порядок: от более дорогих к более дешёвым, при равенстве - по номеру
        ordered = sorted(displaced, key=lambda o: (-o.price, o.number))
        logging.info(f'{self} - для вытеснения выбраны заказы: {ordered}')
        return ordered

    @staticmethod
    def __records_text(records) -> str:
        if not records:
            return 'конфликтующих записей нет'
        return 'конфликтующие записи: ' + '; '.join(
            f'{r.order} [{r.start_time:.2f} - {r.end_time:.2f}]' for r in records)

    def handle_planning_request(self, message, sender):
        params = message.msg_body
        if self.transaction is not None:
            logging.info(f'{self} - занят вытеснением, отказ в планировании '
                         f'{params.get("order")}')
            self.send(sender, Message(MessageType.PLANNING_RESPONSE, False))
            return
        opts = config.get_conflict_options()
        if params.get('variant_name') == 'conflict' and (opts['consent'] or opts['recursive']):
            self.__start_transaction(params, sender)
            return
        adding_result = self.add_order(params)
        result_msg = Message(MessageType.PLANNING_RESPONSE, adding_result)
        self.send(sender, result_msg)

    # ЛР-5, шаг 5
    def add_order(self, params: dict, notify: bool = True) -> bool:
        """Добавление заказа с параметрами в расписание ресурса"""
        variant_name = params.get('variant_name')
        if variant_name == 'conflict':
            expected = set(params.get('displaced_orders', []))
            # Убираются все записи вытесняемых заказов (в том числе стоящие позже нового интервала)
            conflicted_records = [rec for rec in self.entity.schedule if rec.order in expected]
            conflicted_orders = set([rec.order for rec in conflicted_records])
            hit = set(rec.order for rec in self.entity.get_conflicts(params.get('time_from'),
                                                                     params.get('time_to')))
            if not conflicted_orders or conflicted_orders != expected or not hit <= expected:
                # с момента расчёта варианта расписание изменилось
                return False
            if len(conflicted_orders) > 1 and not config.get_conflict_options()['multi']:
                return False

            # Делаем копию расписания. Если заказ разместить не удастся, восстановим его
            old_schedule = copy.copy(self.entity.schedule)
            for rec in conflicted_records:
                self.entity.schedule.remove(rec)
            adding_result = self.entity.add_order_to_schedule(
                params.get('order'), params.get('time_from'),
                params.get('time_to'), params.get('price'), params)
            if not adding_result:
                self.entity.schedule = old_schedule
                logging.info(f'{self} - разместить {params.get("order")} с вытеснением не удалось, '
                             f'расписание восстановлено')
            else:
                displaced = sorted(conflicted_orders, key=lambda o: (-o.price, o.number))
                logging.info(f'{self} - {params.get("order")} размещён по варианту conflict, '
                             f'вытеснены: {displaced}')
                if notify:
                    for _order in displaced:
                        _order.courier = None
                    self.__notify_displaced(displaced)
            return adding_result

        return self.entity.add_order_to_schedule(
            params.get('order'), params.get('time_from'),
            params.get('time_to'), params.get('price'), params)

    # Задания 2 и 3: вытеснение с согласием вытесняемых
    def __start_transaction(self, params: dict, requester):
        order = params.get('order')
        displaced = sorted(params.get('displaced_orders', []), key=lambda o: (-o.price, o.number))
        hit = set(r.order for r in self.entity.get_conflicts(params.get('time_from'),
                                                             params.get('time_to')))
        present = set(r.order for r in self.entity.schedule)
        remaining_end = max([r.end_time for r in self.entity.schedule
                             if r.order not in displaced], default=0.0)
        if (not set(displaced) <= present or not hit <= set(displaced)
                or params.get('time_from') < remaining_end - EPS):
            logging.info(f'{self} - вариант conflict для {order} уже неактуален')
            self.send(requester, Message(MessageType.PLANNING_RESPONSE, False))
            return
        self.transaction = {'params': params, 'requester': requester, 'displaced': displaced,
                            'answers': {}}
        for _order in displaced:
            logging.info(f'{self} - спрашиваю у {_order}, готов ли он уступить место {order}')
            request = {'courier': self.entity, 'new_order': order, 'what_if': params}
            self.send(self.dispatcher.reference_book.get_address(_order),
                      Message(MessageType.CONSENT_REQUEST, request))

    def handle_consent_response(self, message, sender):
        answer = message.msg_body
        if self.transaction is None:
            return
        transaction = self.transaction
        transaction['answers'][answer['order']] = answer
        logging.info(f'{self} - ответ {answer["order"]}: '
                     f'{"согласен" if answer["agree"] else "отказ"} ({answer["reason"]})')
        if len(transaction['answers']) < len(transaction['displaced']):
            return
        self.transaction = None
        params = transaction['params']
        requester = transaction['requester']
        if all(a['agree'] for a in transaction['answers'].values()):
            # вытесняемые, нашедшие новое место заранее (задание 3), повторно не уведомляются
            relocated = config.get_conflict_options()['recursive']
            result = self.add_order(params, notify=not relocated)
            self.send(requester, Message(MessageType.PLANNING_RESPONSE, result))
        else:
            refusers = [o for o, a in transaction['answers'].items() if not a['agree']]
            logging.info(f'{self} - вытеснение {params.get("order")} отклонено: {refusers}')
            self.send(requester, Message(MessageType.REJECTED, {
                'courier': self.entity, 'displaced': list(transaction['displaced'])}))

    def handle_alternatives_request(self, message, sender):
        """Запасные варианты для вытесняемого заказа: свободные места на этом курьере
        (после предполагаемого вытеснения) без новых вытеснений"""
        order = message.msg_body['order']
        what_if = message.msg_body.get('what_if')
        saved_schedule = self.entity.schedule
        try:
            if what_if and what_if['courier'] is self.entity:
                self.entity.schedule = self.entity.simulate_conflict(what_if)
            variants = self.__get_params(order, allow_conflict=False)
        finally:
            self.entity.schedule = saved_schedule
        self.send(sender, Message(MessageType.ALTERNATIVES_RESPONSE, variants))

    # ЛР-5, шаг 5-6 и задание 1: уведомление вытесненных заказов
    def __notify_displaced(self, displaced: typing.List[OrderEntity]):
        """Вытесненные заказы уведомляются по очереди: от более дорогого к более дешёвому.
        Следующий заказ получает сообщение, когда предыдущий закончил поиск нового места;
        так они не борются за одно и то же окно одновременно."""
        if config.get_conflict_options()['multi']:
            self.removal_queue = list(displaced)
            self.__send_next_removal()
        else:
            for _order in displaced:
                self.__send_remove(_order)

    def __send_next_removal(self):
        if self.removal_queue:
            self.__send_remove(self.removal_queue.pop(0))

    def __send_remove(self, order: OrderEntity):
        remove_message = Message(MessageType.REMOVE_ORDER, self.entity)
        removed_order_address = self.dispatcher.reference_book.get_address(order)
        logging.info(f'{self} - уведомляю вытесненный {order}')
        self.send(removed_order_address, remove_message)

    def handle_replan_done(self, message, sender):
        """Вытесненный заказ закончил перепланирование - уведомляем следующий"""
        logging.info(f'{self} - {message.msg_body} закончил перепланирование')
        self.__send_next_removal()

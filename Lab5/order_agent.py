import logging

import config
from agent_base import AgentBase
from message import Message, MessageType

EPS = 1e-6


class OrderAgent(AgentBase):

    MAX_ATTEMPTS = 10
    # Защита от круговых вытеснений: заказ, которого вытесняли столько раз, сам больше не вытесняет
    MAX_DISPLACEMENTS = 3

    def __init__(self):
        super().__init__()
        self.name = 'Агент заказа'
        self.possible_variants = []
        self.unchecked_couriers = []
        self.chosen_variant = None
        self.attempts = 0
        self.displaced_count = 0
        self.removed_by = None
        # отвергнутые вытеснения: (курьер, номера вытесняемых заказов) - второй раз не предлагаем
        self.rejected = set()
        # задание 3: запрос на «переезд» от курьера, у которого заказ вытесняют
        self.relocation = None
        # задание 2: опрос запасных вариантов перед ответом на запрос согласия
        self.consent = None
        self.subscribe(MessageType.PRICE_RESPONSE, self.handle_price_response)
        self.subscribe(MessageType.PLANNING_RESPONSE, self.handle_planning_response)
        # ЛР-5, шаг 6: новый тип сообщения требует и объявления в перечислении, и подписки
        self.subscribe(MessageType.REMOVE_ORDER, self.handle_remove_message)
        self.subscribe(MessageType.REJECTED, self.handle_rejected)
        self.subscribe(MessageType.CONSENT_REQUEST, self.handle_consent_request)
        self.subscribe(MessageType.ALTERNATIVES_RESPONSE, self.handle_alternatives_response)

    def handle_init_message(self, message, sender):
        super().handle_init_message(message, sender)
        self.__send_params_request()

    # step№1
    def __send_params_request(self):

        self.possible_variants = []
        self.unchecked_couriers = []
        all_couriers = self.scene.get_entities_by_type('COURIER')
        logging.info(f'{self} - список курьеров: {all_couriers}')
        for courier in all_couriers:
            if self.relocation and courier is self.relocation['courier']:
                logging.info(f'{self} - {courier} вытесняет заказ, к нему не обращаюсь')
                continue
            if not courier.supports_type(self.entity.order_type):
                logging.info(f'{self} - типы грузов {courier} - {courier.types} '
                             f'не включают {self.entity.order_type}')
                continue
            courier_address = self.dispatcher.reference_book.get_address(courier)
            request_message = Message(MessageType.PRICE_REQUEST, self.entity)
            self.send(courier_address, request_message)
            self.unchecked_couriers.append(courier_address)
        if not self.unchecked_couriers:
            logging.warning(f'{self} - нет курьеров, возящих тип «{self.entity.order_type}»')
            self.__no_variants()

    def handle_price_response(self, message, sender):
        courier_variants = message.msg_body
        self.possible_variants.extend(courier_variants)
        self.unchecked_couriers.remove(sender)
        if not self.unchecked_couriers:
            self.__run_planning()

    def __violation(self, variant) -> float:
        order = self.entity
        return (max(0.0, order.time_from - variant['pickup_time'])
                + max(0.0, variant['time_to'] - order.time_to))

    # step№4
    def __evaluate_variants(self):

        if not self.possible_variants:
            return
        weights = config.get_weights()
        order = self.entity

        for variant in self.possible_variants:
            variant['window_violation'] = self.__violation(variant)

        all_pickups = [var.get('pickup_time') for var in self.possible_variants]
        min_pickup, max_pickup = min(all_pickups), max(all_pickups)
        all_finish_times = [var.get('time_to') for var in self.possible_variants]
        min_finish, max_finish = min(all_finish_times), max(all_finish_times)
        all_prices = [var.get('price') for var in self.possible_variants]
        min_price, max_price = min(all_prices), max(all_prices)
        all_violations = [var.get('window_violation') for var in self.possible_variants]
        min_violation, max_violation = min(all_violations), max(all_violations)

        for variant in self.possible_variants:

            start_efficiency = self.get_decreasing_kpi_value(
                variant.get('pickup_time'), min_pickup, max_pickup)
            finish_efficiency = self.get_decreasing_kpi_value(
                variant.get('time_to'), min_finish, max_finish)
            price_efficiency = self.get_decreasing_kpi_value(
                variant.get('price'), min_price, max_price)
            punctuality_efficiency = self.get_decreasing_kpi_value(
                variant.get('window_violation'), min_violation, max_violation)

            variant['start_efficiency'] = start_efficiency
            variant['finish_efficiency'] = finish_efficiency
            variant['price_efficiency'] = price_efficiency
            variant['punctuality_efficiency'] = punctuality_efficiency

            variant['total_efficiency'] = (weights['start'] * start_efficiency
                                           + weights['finish'] * finish_efficiency
                                           + weights['price'] * price_efficiency
                                           + weights['punctuality'] * punctuality_efficiency)

    @staticmethod
    def __variant_key(variant):
        displaced = tuple(sorted(o.number for o in variant.get('displaced_orders', [])))
        return variant['courier'], displaced

    def __filter_variants(self):
        """Убирает варианты, которые заказу предлагать не нужно"""
        variants = self.possible_variants
        if self.displaced_count >= self.MAX_DISPLACEMENTS:
            kept = [v for v in variants if v['variant_name'] != 'conflict']
            if len(kept) != len(variants):
                logging.info(f'{self} - вытеснялся {self.displaced_count} раз(а), '
                             f'сам больше не вытесняет других')
            variants = kept
        kept = [v for v in variants
                if v['variant_name'] != 'conflict' or self.__variant_key(v) not in self.rejected]
        if len(kept) != len(variants):
            logging.info(f'{self} - отвергнутые ранее варианты с вытеснением не рассматриваются')
        variants = kept
        if self.relocation:
            # переезжать имеет смысл, только если попадание в своё окно не ухудшится
            limit = self.relocation['limit']
            kept = [v for v in variants if self.__violation(v) <= limit + EPS]
            if len(kept) != len(variants):
                logging.info(f'{self} - отброшены варианты, ухудшающие попадание в окно '
                             f'(допустимое нарушение {limit:.2f})')
            variants = kept
        self.possible_variants = variants

    def __run_planning(self):
        self.__filter_variants()
        if not self.possible_variants:
            logging.warning(f'{self} - нет курьера, способного выполнить заказ')
            self.__no_variants()
            return
        self.__evaluate_variants()
        for variant in self.possible_variants:
            logging.info(f'{self} - вариант: {self.__variant_text(variant)}')
        sorted_vars = sorted(self.possible_variants,
                             key=lambda v: (-round(v['total_efficiency'], 9),
                                            v['price'], v['time_to']))
        self.chosen_variant = sorted_vars[0]
        courier = self.chosen_variant['courier']
        logging.info(f'{self} - выбран {courier}, вариант {self.chosen_variant["variant_name"]}, '
                     f'оценка {self.chosen_variant["total_efficiency"]:.3f}, '
                     f'цена {self.chosen_variant["price"]:.2f}, '
                     f'завершение в {self.chosen_variant["time_to"]:.2f}')
        courier_address = self.dispatcher.reference_book.get_address(courier)
        self.send(courier_address, Message(MessageType.PLANNING_REQUEST, self.chosen_variant))

    @staticmethod
    def __variant_text(variant) -> str:
        text = (f'{variant["variant_name"]}: {variant["courier"]}, '
                f'получение {variant["pickup_time"]:.2f}, доставка {variant["time_to"]:.2f}, '
                f'цена {variant["price"]:.2f}, оценка {variant["total_efficiency"]:.3f}')
        if variant.get('displaced_orders'):
            text += f', вытесняет {variant["displaced_orders"]}'
        return text

    def __no_variants(self):
        if self.relocation:
            self.__finish_relocation(False, 'нет подходящего нового места')
        else:
            self.__finish_replanning()

    def handle_planning_response(self, message, sender):
        if message.msg_body:
            logging.info(f'{self} - заказ запланирован у {self.chosen_variant["courier"]}')
            if self.relocation:
                self.__finish_relocation(True, f'новое место у {self.chosen_variant["courier"]}')
            else:
                self.__finish_replanning()
            return
        logging.warning(f'{self} - отказ: вариант уже невыполним, повторяю переговоры')
        self.__retry()

    def __retry(self):
        self.attempts += 1
        if self.attempts >= self.MAX_ATTEMPTS:
            logging.error(f'{self} - исчерпано число попыток')
            self.__no_variants()
            return
        self.__send_params_request()

    def handle_rejected(self, message, sender):
        """Курьер сообщил, что вытесняемый заказ не согласен уступить"""
        info = message.msg_body
        key = (info['courier'], tuple(sorted(o.number for o in info['displaced'])))
        self.rejected.add(key)
        logging.info(f'{self} - вытеснение {info["displaced"]} у {info["courier"]} отклонено, '
                     f'ищу другой вариант')
        self.__retry()

    # ЛР-5, шаг 6
    def handle_remove_message(self, message, sender):
        """Обработка сообщения об удалении с курьера"""
        courier = message.msg_body
        logging.info(f'{self} - удален из расписания курьера {courier}')
        self.displaced_count += 1
        self.removed_by = sender
        self.entity.courier = None
        self.chosen_variant = None
        self.attempts = 0
        self.possible_variants.clear()
        self.__send_params_request()

    def __finish_replanning(self):
        """Вытесненный заказ закончил поиск нового места - сообщаем вытеснившему курьеру"""
        if self.removed_by is not None and config.get_conflict_options()['multi']:
            self.send(self.removed_by, Message(MessageType.REPLAN_DONE, self.entity))
        self.removed_by = None

    # Задания 2 и 3: запрос согласия на уступку
    def __current_violation(self) -> float:
        if self.chosen_variant is None:
            return 0.0
        return self.__violation(self.chosen_variant)

    def handle_consent_request(self, message, sender):
        request = message.msg_body
        courier = request['courier']
        logging.info(f'{self} - {courier} просит уступить место заказу {request["new_order"]}')
        if config.get_conflict_options()['recursive']:
            # Задание 3: сначала найти новое место, и только потом освободить текущее
            self.relocation = {'courier': courier, 'reply_to': sender,
                               'limit': self.__current_violation()}
            self.attempts = 0
            self.__send_params_request()
            return
        # Задание 2: выяснить, есть ли куда переехать, ничего не меняя
        self.consent = {'courier': courier, 'reply_to': sender, 'variants': [],
                        'pending': [], 'what_if': request['what_if']}
        for other in self.scene.get_entities_by_type('COURIER'):
            if not other.supports_type(self.entity.order_type):
                continue
            address = self.dispatcher.reference_book.get_address(other)
            body = {'order': self.entity, 'what_if': request['what_if']}
            self.send(address, Message(MessageType.ALTERNATIVES_REQUEST, body))
            self.consent['pending'].append(address)

    def handle_alternatives_response(self, message, sender):
        if self.consent is None:
            return
        self.consent['variants'].extend(message.msg_body)
        self.consent['pending'].remove(sender)
        if self.consent['pending']:
            return
        consent, self.consent = self.consent, None
        limit = self.__current_violation()
        suitable = [v for v in consent['variants'] if self.__violation(v) <= limit + EPS]
        if suitable:
            best = min(suitable, key=lambda v: (v['time_to'], v['price']))
            agree = True
            reason = (f'есть куда переехать: {best["courier"]}, вариант {best["variant_name"]}, '
                      f'доставка в {best["time_to"]:.2f}')
        else:
            agree = False
            reason = (f'некуда переехать без ухудшения попадания в окно '
                      f'{self.entity.time_from:g}-{self.entity.time_to:g}')
        self.__answer_consent(consent['reply_to'], agree, reason, False)

    def __finish_relocation(self, agree: bool, reason: str):
        relocation, self.relocation = self.relocation, None
        self.attempts = 0
        self.__answer_consent(relocation['reply_to'], agree, reason, agree)

    def __answer_consent(self, address, agree, reason, relocated):
        body = {'order': self.entity, 'agree': agree, 'reason': reason, 'relocated': relocated}
        self.send(address, Message(MessageType.CONSENT_RESPONSE, body))

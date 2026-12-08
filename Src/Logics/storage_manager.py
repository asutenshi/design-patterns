import json
import uuid
from collections.abc import Callable, Hashable
from copy import copy
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import ClassVar, Self, cast, override

from Src.Core.abstract_manager import AbstractManager
from Src.Core.base_entity import BaseEntity
from Src.Core.common_validator import CommonValidator
from Src.Core.entity_type import EntityType
from Src.Core.event_type import EventType
from Src.Core.exception import (
    ArgumentsException,
    OperationException,
)
from Src.Core.log_level import LogLevel
from Src.Core.log_subsystem import LogSubsystem
from Src.Core.named_entity import NamedEntity
from Src.Core.unique_collection import UniqueCollection
from Src.Dtos.event_dto import EventDto
from Src.Logics.deserializer_factory import DeserializerFactory
from Src.Logics.observer import Observer
from Src.Logics.reference_scanner import ReferenceScanner
from Src.Logics.settings_manager import SettingsManager
from Src.Models.nomenclature_catalog import NomenclatureCatalog
from Src.Models.nomenclature_group_model import NomenclatureGroupModel
from Src.Models.nomenclature_model import NomenclatureModel
from Src.Models.range_model import RangeModel
from Src.Models.recipe_model import RecipeModel
from Src.Models.transaction_model import TransactionModel
from Src.Models.warehouse_model import WarehouseModel


@dataclass(frozen=True)
class _EntityKind:
    """Описание типа сущности хранилища: всё, что хранилищу нужно знать о коллекции этого типа.

    Из таблицы таких описаний (``StorageManager._KINDS``) хранилище строит коллекции, проверяет класс
    добавляемых сущностей и сопоставляет коллекции с ключами файла выгрузки. Новый тип сущности
    подключается строкой в таблице, значением в ``EntityType`` и свойством для выгрузки.
    """

    # Класс модели: сущности этого типа должны быть его экземплярами
    model_class: type[NamedEntity]
    # Функция ключа уникальности коллекции (наименование или результат карты)
    key_func: Callable[[NamedEntity], Hashable]
    # Ключ коллекции в файле выгрузки: имя свойства, под которым ConverterFactory выгружает коллекцию
    file_key: str

class StorageManager(AbstractManager):
    """Хранилище коллекций доменных моделей (Singleton).

    Коллекции единиц, групп, номенклатуры и складов не содержат дубликатов по наименованию
    (без учёта регистра). Коллекция технологических карт содержит не более одной карты
    на номенклатуру-результат; карту полуфабриката находит ``find_recipe()``.
    Сущность по типу и коду находит ``find()``, сущности, ссылающиеся на сущность с заданным кодом, —
    ``find_referrers()``: для него хранилище ведёт обратный индекс ссылок, поэтому все сущности попадают
    в коллекции только через ``add()``.

    Отдельно от коллекций хранилище ведёт журнал складских операций (``transactions``): он только дописывается
    через ``add_transaction()`` и не входит в ``_KINDS``, поэтому CRUD API на записи журнала не распространяется.

    Хранилище только хранит и отдаёт сущности: ``add``, ``remove`` и ``replace`` меняют коллекции и следят
    за их целостностью (класс сущности соответствует типу, ключ не повторяется). Сценарии создания, изменения
    и удаления с бизнес-правилами (проверка ссылок, уникальность кода) выполняет ``EntityService``.

    Источник данных ``load()`` выбирает так:

    - указан файл (``file_name``) — коллекции читаются из JSON-файла в формате выгрузки через
      ``ConverterFactory``; настройки при этом не нужны и не читаются. Какие коллекции есть в хранилище,
      описано один раз, в таблице ``_KINDS``, а порядок их загрузки задаёт файл: модели в нём записаны
      целиком, поэтому порядок на результат не влияет;
    - файла нет, и в настройках стоит флаг ``is_first_start`` — коллекции наполняются начальными данными;
    - иначе коллекции остаются пустыми: чтение из БД появится вместе с SQLite.

    Хранилище зависит от менеджера настроек: ``load()`` принимает его параметром,
    по умолчанию берёт единственный экземпляр SettingsManager. Настройки должны быть
    загружены заранее, сам ``load()`` их не загружает.

    Начальные данные формируются здесь же, в приватных методах, через фабричные методы моделей:
    единицы, группы, склады, номенклатура и четыре карты из Recipes.md. Когда их станет много
    (рестораны, сотрудники), их стоит вынести в отдельный класс.
    """

    # Единственный экземпляр этого класса
    _instance: ClassVar["StorageManager | None"] = None

    # Описания типов сущностей: единственное место, где перечислены коллекции хранилища.
    # Порядок задаёт порядок обхода коллекций (all_entities, entities по всем типам)
    _KINDS: ClassVar[dict[EntityType, _EntityKind]] = {
        EntityType.NOMENCLATURE: _EntityKind(NomenclatureModel, NamedEntity.name_key, "nomenclatures"),
        EntityType.NOMENCLATURE_GROUP: _EntityKind(NomenclatureGroupModel, NamedEntity.name_key, "nomenclature_groups"),
        EntityType.RANGE: _EntityKind(RangeModel, NamedEntity.name_key, "ranges"),
        EntityType.WAREHOUSE: _EntityKind(WarehouseModel, NamedEntity.name_key, "warehouses"),
        # Карта уникальна по номенклатуре-результату; в коллекцию карт попадают только RecipeModel (_validate_entity)
        EntityType.RECIPE: _EntityKind(
            RecipeModel, cast(Callable[[NamedEntity], Hashable], RecipeModel.result_key), "recipes"
        ),
    }

    # Коллекции сущностей по типам, строятся по _KINDS
    _entities: dict[EntityType, UniqueCollection[NamedEntity]]

    # Обратный индекс ссылок: код сущности → сущности хранилища, которые на неё ссылаются
    _referrers: dict[uuid.UUID, list[BaseEntity]]

    # Сканер прямых ссылок сущностей для ведения обратного индекса
    _scanner: ReferenceScanner

    # Ключ журнала складских операций в файле выгрузки: имя свойства transactions
    _TRANSACTIONS_FILE_KEY: ClassVar[str] = "transactions"

    # Журнал складских операций в порядке проведения
    _transactions: list[TransactionModel]

    def __new__(cls) -> Self:
        """Возвращает единственный экземпляр класса, при первом обращении создаёт его.

        Состояние готовится здесь, а не в __init__: Python вызывает __init__
        при каждом обращении к классу. Экземпляр ищется в cls.__dict__, а не через
        getattr, чтобы наследник не получил экземпляр родителя.
        """
        instance = cast(Self | None, cls.__dict__.get("_instance"))
        if instance is None:
            instance = super().__new__(cls)
            instance._initialize()
            # Сохранение после хука: если он упадёт, полусозданного экземпляра не останется
            cls._instance = instance
        return instance

    @override
    def _initialize(self) -> None:
        """Готовит флаг загрузки, сканер ссылок и создаёт пустые коллекции."""
        super()._initialize()
        self._scanner = ReferenceScanner()
        self._reset_collections()

    def _reset_collections(self) -> None:
        """Создаёт пустые коллекции сущностей, пустой журнал и пустой обратный индекс ссылок.

        Вызывается при создании экземпляра и в load() для сброса состояния. Индекс очищается вместе
        с коллекциями: иначе в нём остались бы ссылки сущностей, которых в хранилище уже нет.
        """
        self._entities = {entity_type: UniqueCollection(kind.key_func) for entity_type, kind in self._KINDS.items()}
        self._transactions = []
        self._referrers = {}

    @override
    def load(self, settings_manager: SettingsManager | None = None, file_name: str | None = None) -> None:
        """Пересоздаёт коллекции и наполняет их из файла или начальными данными.

        Флаг is_loaded выставляется только после успеха. При ошибке коллекции пусты.

        :param settings_manager: Менеджер настроек, от которого зависит хранилище,
            None — единственный экземпляр SettingsManager. Настройки в нём должны быть загружены.
            Не используется, если указан ``file_name``.
        :param file_name: Путь к JSON-файлу с выгрузкой хранилища. Если указан, данные читаются из него,
            а флаг первого запуска не учитывается. None — файл не читается.
        :raises OperationException: Если настройки не загружены, начальные данные содержат дубликаты
            либо файл недоступен, не является выгрузкой хранилища или содержит некорректные данные.
        """
        self._is_loaded = False
        if file_name is not None:
            self._reset_collections()
            self._load_from_file(file_name)
            self._is_loaded = True
            return

        # Зависимость разрешается здесь, а не в _initialize: хук не должен зависеть от других менеджеров
        if settings_manager is None:
            settings_manager = SettingsManager()
        is_first_start = settings_manager.settings.is_first_start

        self._reset_collections()
        if is_first_start:
            try:
                self._fill_first_start_data()
            except ArgumentsException as ex:
                self._reset_collections()
                raise OperationException(f"Не удалось сформировать начальные данные: {ex}") from ex
        self._is_loaded = True

    def _collections(self) -> dict[str, EntityType]:
        """Возвращает состав хранилища: ключ коллекции в файле и тип сущностей этой коллекции.

        Ключи совпадают с именами свойств, под которыми ``ConverterFactory`` выгружает коллекции.
        Модели из файла добавляются через ``add()`` с этим типом: он проверяет класс модели (тип выбирает
        файл, ``model_type``, и в коллекцию единиц не должна попасть, например, группа) и записывает
        ссылки в обратный индекс. Ключи берутся из таблицы ``_KINDS``.

        :return: Типы сущностей по ключам коллекций.
        """
        return {kind.file_key: entity_type for entity_type, kind in self._KINDS.items()}

    def _load_from_file(self, file_name: str) -> None:
        """Наполняет коллекции из JSON-файла с выгрузкой хранилища.

        Коллекции загружаются в том порядке, в каком они записаны в файле, и в одной сессии десериализации.
        Модель, которая встречается в файле много раз (в своей коллекции и внутри других моделей), собирается
        при первой встрече и дальше берётся из кэша. Поэтому порядок коллекций не важен, а единица измерения,
        группа и номенклатура становятся одним объектом. Это важно для ``find_recipe``, который сравнивает
        номенклатуры по тождеству. Лишние ключи файла (``is_loaded``) игнорируются. Журнал складских операций
        (``transactions``) необязателен: в выгрузках, сделанных до появления журнала, его нет.

        :param file_name: Путь к файлу.
        :raises OperationException: Если файл недоступен, не является выгрузкой хранилища, в нём нет
            коллекции, данные некорректны или содержат дубликаты. Коллекции при этом очищаются.
        """
        path = Path(file_name)
        try:
            data = self._read_file(path)
            collections = self._collections()
            missing = [key for key in collections if key not in data]
            if missing:
                raise OperationException(f"В файле хранилища нет коллекций: {', '.join(missing)}")

            factory = DeserializerFactory()
            with factory.session():
                for key, items in data.items():
                    entity_type = collections.get(key)
                    if entity_type is not None:
                        self._load_collection(factory, key, items, entity_type)
                    elif key == self._TRANSACTIONS_FILE_KEY:
                        self._load_transactions(factory, items)
        except ArgumentsException as ex:
            self._reset_collections()
            raise OperationException(f"Не удалось загрузить хранилище из файла {path}: {ex}") from ex
        except OperationException:
            self._reset_collections()
            raise

    @staticmethod
    def _read_file(path: Path) -> dict[str, object]:
        """Читает JSON-файл с выгрузкой хранилища.

        :param path: Путь к файлу.
        :return: Корневой JSON-объект.
        :raises OperationException: Если файл недоступен, не читается как UTF-8 JSON
            или его корень не объект.
        """
        try:
            with path.open(encoding="utf-8") as file:
                data = json.load(file)  # pyright: ignore[reportAny]
        except (OSError, ValueError) as ex:
            raise OperationException(f"Не удалось прочитать файл хранилища {path}: {ex}") from ex

        if not isinstance(data, dict):
            raise OperationException(f"Файл хранилища {path} должен содержать JSON-объект")
        return cast(dict[str, object], data)

    def _load_collection(self, factory: DeserializerFactory, key: str, items: object, entity_type: EntityType) -> None:
        """Десериализует одну коллекцию из данных файла и добавляет модели в коллекцию хранилища.

        :param factory: Фабрика десериализаторов с открытой сессией.
        :param key: Ключ коллекции в файле, для текста ошибки.
        :param items: Данные коллекции из файла.
        :param entity_type: Тип сущностей коллекции (см. ``_collections``).
        :raises OperationException: Если в данных ссылка на неизвестную модель.
        :raises ArgumentsException: Если коллекция не список, модель некорректна, другого типа или повторяется.
        """
        models = cast(list[object], CommonValidator.validate_instance(items, list, key, "Ожидается список"))
        for item in models:
            model = CommonValidator.validate_instance(
                factory.deserialize(item), NamedEntity, key, "Ожидается сущность хранилища"
            )
            self.add(entity_type, model)

    def _load_transactions(self, factory: DeserializerFactory, items: object) -> None:
        """Десериализует журнал складских операций из данных файла и проводит записи через ``add_transaction()``.

        :param factory: Фабрика десериализаторов с открытой сессией.
        :param items: Данные журнала из файла.
        :raises OperationException: Если в данных ссылка на неизвестную модель.
        :raises ArgumentsException: Если журнал не список или запись некорректна.
        """
        key = self._TRANSACTIONS_FILE_KEY
        models = cast(list[object], CommonValidator.validate_instance(items, list, key, "Ожидается список"))
        for item in models:
            self.add_transaction(
                CommonValidator.validate_instance(
                    factory.deserialize(item), TransactionModel, key, "Ожидается запись журнала"
                )
            )

    def _fill_first_start_data(self) -> None:
        """Наполняет коллекции начальными данными.

        Номенклатура ссылается на те же объекты единиц и групп, что лежат в коллекциях, а карты —
        на те же объекты номенклатуры: каждый объект создаётся один раз и добавляется в коллекцию.
        Карты создаются от полуфабрикатов к блюду: борщ собирает полуфабрикаты снимками их карт.

        :raises ArgumentsException: Если начальные данные содержат дубликаты.
        """
        kilogram = RangeModel.create_kilogram()
        liter = RangeModel.create_liter()
        for unit in (kilogram.base, kilogram, liter.base, liter, RangeModel.create_piece()):
            self.add(EntityType.RANGE, unit)

        for group in (
            NomenclatureGroupModel.create_meat(),
            NomenclatureGroupModel.create_dairy(),
            NomenclatureGroupModel.create_vegetables(),
            NomenclatureGroupModel.create_grocery(),
            NomenclatureGroupModel.create_semi_finished(),
            NomenclatureGroupModel.create_dishes(),
            NomenclatureGroupModel.create_packaging(),
        ):
            self.add(EntityType.NOMENCLATURE_GROUP, group)

        for nomenclature in self._create_nomenclatures():
            self.add(EntityType.NOMENCLATURE, nomenclature)

        for warehouse in (
            WarehouseModel.create_restaurant_warehouse(),
            WarehouseModel.create_workshop_warehouse(),
        ):
            self.add(EntityType.WAREHOUSE, warehouse)

        catalog = NomenclatureCatalog(self.nomenclatures)
        bouillon = RecipeModel.create_beef_bouillon(catalog)
        boiled_beef = RecipeModel.create_boiled_beef(catalog)
        beet_fry = RecipeModel.create_beet_fry(catalog)
        borscht = RecipeModel.create_borscht(catalog, bouillon, boiled_beef, beet_fry)
        for recipe in (bouillon, boiled_beef, beet_fry, borscht):
            self.add(EntityType.RECIPE, recipe)

        for transaction in self._create_transactions():
            self.add_transaction(transaction)

    def _create_nomenclatures(self) -> list[NomenclatureModel]:
        """Создаёт начальную номенклатуру на основе уже заполненных единиц и групп.

        Три старые позиции (Говядина, Молоко, Стакан) остаются, остальные нужны картам из Recipes.md.
        Вес базовой единицы: для граммов и миллилитров воды — 1, для масла — плотность, для штучных — вес штуки.

        :return: Список номенклатуры в порядке добавления.
        """
        ranges = {item.name: item for item in self.ranges}
        groups = {item.name: item for item in self.nomenclature_groups}
        kilogram, liter, piece = ranges["килограмм"], ranges["литр"], ranges["штука"]
        meat, dairy = groups["Мясные продукты"], groups["Молочные продукты"]
        vegetables, grocery = groups["Овощи"], groups["Бакалея"]
        semi_finished, dishes, packaging = groups["Полуфабрикаты"], groups["Блюда"], groups["Упаковка"]
        raw = NomenclatureModel.create_raw_material
        semi = NomenclatureModel.create_semi_finished

        return [
            raw("Говядина", "Говядина охлаждённая", meat, kilogram, 1),
            # Плотность молока принята за 1 г/мл
            raw("Молоко", "Молоко пастеризованное 3,2%", dairy, liter, 1),
            NomenclatureModel.create_packaging("Стакан", "Стакан бумажный 300 мл", packaging, piece, 10),
            raw("Кости говяжьи мозговые", "Кости говяжьи мозговые охлаждённые", meat, kilogram, 1),
            raw("Говядина (мякоть)", "Говядина (мякоть) охлаждённая", meat, kilogram, 1),
            raw("Лук репчатый", "Лук репчатый свежий", vegetables, kilogram, 1),
            raw("Морковь", "Морковь столовая свежая", vegetables, kilogram, 1),
            raw("Свёкла", "Свёкла столовая свежая", vegetables, kilogram, 1),
            raw("Картофель", "Картофель свежий", vegetables, kilogram, 1),
            raw("Капуста белокочанная", "Капуста белокочанная свежая", vegetables, kilogram, 1),
            raw("Укроп", "Укроп свежий", vegetables, kilogram, 1),
            # Один лавровый лист весит около 0,5 г
            raw("Лавровый лист", "Лавровый лист сушёный", grocery, piece, 0.5),
            raw("Перец чёрный горошком", "Перец чёрный горошком", grocery, kilogram, 1),
            raw("Соль", "Соль пищевая поваренная", grocery, kilogram, 1),
            raw("Томатная паста", "Томатная паста", grocery, kilogram, 1),
            # Плотность подсолнечного масла около 0,92 г/мл
            raw("Масло подсолнечное", "Масло подсолнечное рафинированное", grocery, liter, 0.92),
            raw("Уксус 9%", "Уксус столовый 9%", grocery, liter, 1),
            raw("Сахар", "Сахар-песок", grocery, kilogram, 1),
            raw("Сметана 20%", "Сметана 20% жирности", dairy, kilogram, 1),
            NomenclatureModel.create_packaging(
                "Контейнер для супа 500 мл",
                "Контейнер для супа 500 мл (только для доставки, п. 3.3 ТЗ)",
                packaging,
                piece,
                20,
            ),
            # Плотность бульона принята за 1 г/мл
            semi("Бульон костный говяжий", "Бульон костный говяжий (полуфабрикат)", semi_finished, liter, 1),
            semi("Говядина отварная", "Говядина отварная нарезанная (полуфабрикат)", semi_finished, kilogram, 1),
            semi("Зажарка свекольная", "Зажарка свекольная (полуфабрикат)", semi_finished, kilogram, 1),
            # Порция борща — 500 г
            NomenclatureModel.create_dish("Борщ с говядиной", "Борщ с говядиной, порция 500 г", dishes, piece, 500),
        ]

    def _create_transactions(self) -> list[TransactionModel]:
        """Создаёт начальные записи журнала на основе уже заполненных единиц, номенклатуры и складов.

        Записи покрывают сентябрь — ноябрь 2026, чтобы ОСВ за октябрь имела остаток на начало и записи
        после конца периода. Говядина приходит в килограммах и расходуется в граммах: так видно пересчёт
        в базовую единицу.

        :return: Список записей в порядке проведения.
        """
        ranges = {item.name: item for item in self.ranges}
        nomenclatures = {item.name: item for item in self.nomenclatures}
        warehouses = {item.name: item for item in self.warehouses}
        gram, kilogram = ranges["грамм"], ranges["килограмм"]
        milliliter, liter = ranges["миллилитр"], ranges["литр"]
        beef, potato, milk = nomenclatures["Говядина"], nomenclatures["Картофель"], nomenclatures["Молоко"]
        restaurant, workshop = warehouses["Склад ресторана"], warehouses["Склад производственного цеха"]

        return [
            TransactionModel(beef, restaurant, kilogram, 5, datetime(2026, 9, 1, 10, 0)),
            TransactionModel(beef, restaurant, gram, -2000, datetime(2026, 9, 10, 18, 30)),
            TransactionModel(milk, workshop, liter, 5, datetime(2026, 10, 3, 9, 0)),
            TransactionModel(beef, restaurant, kilogram, 3, datetime(2026, 10, 5, 11, 0)),
            TransactionModel(potato, restaurant, kilogram, 10, datetime(2026, 10, 7, 8, 0)),
            TransactionModel(beef, restaurant, gram, -4000, datetime(2026, 10, 12, 20, 0)),
            TransactionModel(milk, workshop, milliliter, -1500, datetime(2026, 10, 20, 14, 0)),
            TransactionModel(beef, workshop, kilogram, 2, datetime(2026, 10, 31, 23, 0)),
            TransactionModel(beef, restaurant, kilogram, 1, datetime(2026, 11, 15, 12, 0)),
        ]

    def find_recipe(self, nomenclature: NomenclatureModel) -> RecipeModel | None:
        """Возвращает технологическую карту, результатом которой является номенклатура.

        :param nomenclature: Искомая номенклатура-результат.
        :return: Карта или None, если карты нет (например, у сырья).
        """
        return next((recipe for recipe in self.recipes if recipe.result is nomenclature), None)

    def find_recipe_by_name(self, name: str) -> RecipeModel | None:
        """Возвращает технологическую карту по наименованию без учёта регистра и пробелов по краям.

        Уникальность наименований карт хранилище не гарантирует (уникален только результат),
        поэтому при совпадении нескольких возвращается первая добавленная.

        :param name: Наименование карты.
        :return: Карта или None, если карты с таким наименованием нет.
        :raises ArgumentsException: Если наименование не строка.
        """
        name = CommonValidator.validate_instance(name, str, "name", "Ожидается строка")
        key = name.strip().casefold()
        return next((recipe for recipe in self.recipes if recipe.name_key() == key), None)

    def _entity_collections(self) -> dict[EntityType, UniqueCollection[NamedEntity]]:
        """Возвращает все коллекции хранилища по типам сущностей.

        Коллекции строит ``_reset_collections()`` по таблице ``_KINDS``: ими пользуются ``find()``, ``add()``,
        ``remove()`` и ``replace()``. Не путать с ``_collections()``: тот описывает загрузку из файла
        (ключи файла и типы сущностей). Коллекции типизированы базовым классом ``NamedEntity``,
        а класс добавляемой сущности проверяет ``_validate_entity()`` по ``_KINDS``.

        :return: Коллекции хранилища по типам сущностей.
        """
        return self._entities

    def find_referrers(self, target_id: uuid.UUID) -> list[BaseEntity]:
        """Возвращает сущности хранилища, которые ссылаются на сущность с указанным кодом.

        Ответ берётся из обратного индекса «код цели → ссылающиеся сущности» за одно обращение к словарю,
        без обхода коллекций. Индекс ведут ``add()``, ``remove()`` и ``replace()`` с помощью
        ``ReferenceScanner``, а начальные данные и данные из файла попадают в хранилище тоже через ``add()``.
        Результат нужен ``EntityService``, чтобы
        запретить удалять сущность или менять ей код, пока на неё кто-то ссылается (Docs/.homework.md, п. 3).
        Сама сущность в результат не попадает, даже если ссылается на себя (базовая единица), и сущность
        с несколькими ссылками на цель возвращается один раз. Ссылки внутри состава карты учитываются:
        сырьё, которое входит только в основание строки, тоже считается связанным с картой. Записи журнала
        складских операций тоже попадают в индекс: номенклатуру из складского учёта удалить нельзя (п. 6.2 ТЗ).

        :param target_id: Код сущности, на которую ищутся ссылки. Существование сущности не проверяется:
            для неизвестного кода результат пуст.
        :return: Копия списка сущностей, ссылающихся на цель, в порядке их записи в индекс.
        :raises ArgumentsException: Если код не UUID.
        """
        target_id = CommonValidator.validate_instance(target_id, uuid.UUID, "target_id", "Ожидается UUID")
        return list(self._referrers.get(target_id, []))

    def find(self, entity_type: EntityType, entity_id: uuid.UUID) -> NamedEntity | None:
        """Возвращает сущность указанного типа по коду.

        Ищет перебором: ключи коллекций — наименования или результат карты, а не код.

        :param entity_type: Тип сущности, определяет коллекцию поиска.
        :param entity_id: Код (идентификатор) сущности.
        :return: Сущность или None, если сущности с таким кодом нет.
        :raises ArgumentsException: Если тип не EntityType, код не UUID
            или для типа нет коллекции.
        """
        entity_type = CommonValidator.validate_instance(entity_type, EntityType, "entity_type", "Ожидается тип сущности")
        entity_id = CommonValidator.validate_instance(entity_id, uuid.UUID, "entity_id", "Ожидается UUID")
        collection = self._entity_collections().get(entity_type)
        if collection is None:
            raise ArgumentsException("entity_type", f"Поиск сущностей типа {entity_type.value} не поддерживается")

        return next((entity for entity in collection if entity.id == entity_id), None)

    def entities(self, entity_type: EntityType) -> list[NamedEntity]:
        """Возвращает копию списка сущностей указанного типа в порядке добавления.

        Общий доступ к коллекции по типу для API: свойства ``ranges``, ``nomenclatures`` и другие
        дают то же самое, но каждое для своего типа.

        :param entity_type: Тип сущности, определяет коллекцию.
        :return: Сущности этого типа; изменение списка не меняет хранилище.
        :raises ArgumentsException: Если тип не EntityType.
        """
        entity_type = CommonValidator.validate_instance(entity_type, EntityType, "entity_type", "Ожидается тип сущности")
        return list(self._entity_collections()[entity_type])

    def entity_class(self, entity_type: EntityType) -> type[NamedEntity]:
        """Возвращает класс модели, которым должны быть сущности указанного типа.

        :param entity_type: Тип сущности.
        :return: Класс модели этого типа.
        :raises ArgumentsException: Если тип не EntityType.
        """
        entity_type = CommonValidator.validate_instance(entity_type, EntityType, "entity_type", "Ожидается тип сущности")
        return self._KINDS[entity_type].model_class

    def all_entities(self) -> list[NamedEntity]:
        """Возвращает все сущности всех коллекций хранилища в порядке обхода коллекций."""
        return [entity for collection in self._entity_collections().values() for entity in collection]

    def add(self, entity_type: EntityType, entity: NamedEntity) -> None:
        """Добавляет сущность в коллекцию её типа.

        Хранилище следит только за целостностью своих коллекций: класс сущности соответствует типу,
        ключ (наименование или результат карты) не повторяется. Бизнес-правила (уникальность кода,
        ссылки на сущности хранилища) проверяет ``EntityService``. После добавления ссылки сущности
        записываются в обратный индекс для ``find_referrers()``; при ошибке индекс не меняется.

        :param entity_type: Тип сущности, определяет коллекцию.
        :param entity: Добавляемая сущность.
        :raises ArgumentsException: Если тип не EntityType, сущность не того класса
            или её ключ уже есть в коллекции.
        """
        entity = self._validate_entity(entity_type, entity)
        self._entity_collections()[entity_type].add(entity)
        self._index_references(entity)

    def remove(self, entity_type: EntityType, entity: NamedEntity) -> None:
        """Убирает сущность из коллекции её типа. Ссылки на неё не проверяются: это делает ``EntityService``.

        Ссылки самой сущности вычёркиваются из обратного индекса.

        :param entity_type: Тип сущности, определяет коллекцию.
        :param entity: Удаляемая сущность.
        :raises ArgumentsException: Если тип не EntityType, сущность не того класса или её нет в коллекции.
        """
        entity = self._validate_entity(entity_type, entity)
        collection = self._entity_collections()[entity_type]
        collection.remove(collection.key_of(entity))
        self._unindex_references(entity)

    def remove_with_recipe_updates(
        self, nomenclature: NomenclatureModel, updates: list[tuple[RecipeModel, RecipeModel]]
    ) -> None:
        """Применяет очистку карт и удаляет позицию, восстанавливая данные и индекс при сбое."""
        if not updates:
            self.remove(EntityType.NOMENCLATURE, nomenclature)
            return

        original_recipes = [(recipe, copy(recipe)) for recipe, _ in updates]
        original_referrers = {target: list(referrers) for target, referrers in self._referrers.items()}
        collection = self._entity_collections()[EntityType.NOMENCLATURE]
        original_nomenclatures = list(collection)
        try:
            for recipe, updated in updates:
                self.replace(EntityType.RECIPE, recipe, updated)
            self.remove(EntityType.NOMENCLATURE, nomenclature)
        except Exception:
            for recipe, original in original_recipes:
                recipe.replace_state(original)
            restored = UniqueCollection(self._KINDS[EntityType.NOMENCLATURE].key_func)
            for item in original_nomenclatures:
                restored.add(item)
            self._entity_collections()[EntityType.NOMENCLATURE] = restored
            self._referrers = original_referrers
            raise

    def replace(self, entity_type: EntityType, entity: NamedEntity, state: NamedEntity) -> None:
        """Переносит в сущность хранилища состояние другой сущности, сама сущность остаётся тем же объектом.

        Поэтому ссылающиеся сущности видят изменения. Коллекция хранит элемент под ключом, вычисленным
        при добавлении: если ключ (наименование) меняется, сущность перекладывается под новый ключ.
        Новый ключ проверяется до первого изменения, при ошибке хранилище не меняется. Ссылки сущности
        могут поменяться, поэтому индекс обновляется в два шага: старые ссылки вычёркиваются до
        ``replace_state``, новые записываются после.

        :param entity_type: Тип сущности, определяет коллекцию.
        :param entity: Сущность хранилища, которая меняется.
        :param state: Сущность того же типа с новым состоянием; в хранилище не добавляется.
        :raises ArgumentsException: Если аргументы не того типа или новый ключ занят другой сущностью.
        """
        entity = self._validate_entity(entity_type, entity)
        state = self._validate_entity(entity_type, state)
        collection = self._entity_collections()[entity_type]
        old_key = collection.key_of(entity)
        new_key = collection.key_of(state)
        if new_key != old_key and collection.has_key(new_key):
            raise ArgumentsException("state", f"Элемент с ключом {new_key!r} уже есть в коллекции")

        if new_key != old_key:
            collection.remove(old_key)
        # Вычёркиваем по старым ссылкам до replace_state: после него ссылки сущности уже новые
        self._unindex_references(entity)
        entity.replace_state(state)
        self._index_references(entity)
        if new_key != old_key:
            collection.add(entity)

    def _index_references(self, entity: BaseEntity) -> None:
        """Записывает сущность в обратный индекс под кодом каждой сущности, на которую она ссылается.

        Прямые ссылки находит ``ReferenceScanner`` без повторов, поэтому сущность с несколькими
        ссылками на цель (сырьё в строке карты и в основании) записывается один раз.
        """
        for target in self._scanner.scan(entity):
            self._referrers.setdefault(target.id, []).append(entity)

    def _unindex_references(self, entity: BaseEntity) -> None:
        """Вычёркивает сущность из обратного индекса по её текущим ссылкам.

        Ссылки сущности должны быть теми же, что при записи в индекс: в ``replace`` метод вызывается
        до ``replace_state``.
        """
        for target in self._scanner.scan(entity):
            self._referrers[target.id].remove(entity)

    def _validate_entity(self, entity_type: EntityType, entity: NamedEntity) -> NamedEntity:
        """Проверяет, что сущность — экземпляр класса модели указанного типа.

        :return: Та же сущность.
        :raises ArgumentsException: Если тип не EntityType или сущность другого класса.
        """
        model_class = self.entity_class(entity_type)
        return CommonValidator.validate_instance(
            entity, model_class, "entity", f"Для типа {entity_type.value} ожидается {model_class.__name__}"
        )

    @property
    def ranges(self) -> list[RangeModel]:
        """Возвращает копию списка единиц измерения."""
        return cast(list[RangeModel], list(self._entities[EntityType.RANGE]))

    @property
    def nomenclature_groups(self) -> list[NomenclatureGroupModel]:
        """Возвращает копию списка групп номенклатуры."""
        return cast(list[NomenclatureGroupModel], list(self._entities[EntityType.NOMENCLATURE_GROUP]))

    @property
    def nomenclatures(self) -> list[NomenclatureModel]:
        """Возвращает копию списка номенклатуры."""
        return cast(list[NomenclatureModel], list(self._entities[EntityType.NOMENCLATURE]))

    @property
    def warehouses(self) -> list[WarehouseModel]:
        """Возвращает копию списка складов."""
        return cast(list[WarehouseModel], list(self._entities[EntityType.WAREHOUSE]))

    @property
    def recipes(self) -> list[RecipeModel]:
        """Возвращает копию списка технологических карт."""
        return cast(list[RecipeModel], list(self._entities[EntityType.RECIPE]))

    @property
    def transactions(self) -> list[TransactionModel]:
        """Возвращает копию журнала складских операций в порядке проведения.

        Копия, а не сам список: удалить или подменить запись снаружи нельзя.
        """
        return list(self._transactions)

    def add_transaction(self, transaction: TransactionModel) -> None:
        """Проводит запись в журнале складских операций.

        Журнал только дописывается: методов изменения и удаления записей нет (Docs/DomainEntities.md).
        Записи не входят в ``_KINDS`` и ``EntityType``, поэтому общий CRUD API на них не распространяется.
        Ссылки записи попадают в обратный индекс, поэтому номенклатуру, склад и единицу из журнала
        ``EntityService`` удалить не даст. Существование ссылок в хранилище проверяет вызывающий.

        :param transaction: Запись журнала.
        :raises ArgumentsException: Если передана не запись журнала.
        """
        transaction = CommonValidator.validate_instance(
            transaction, TransactionModel, "transaction", "Ожидается запись журнала"
        )
        self._transactions.append(transaction)
        self._index_references(transaction)
        operation = "приход" if transaction.quantity > 0 else "расход"
        Observer.notify(
            EventDto(
                event_type=EventType.TRANSACTION_ADDED,
                subsystem=LogSubsystem.WAREHOUSE,
                level=LogLevel.INFO,
                message=(
                    f"Складская операция: {operation} {abs(transaction.quantity)} {transaction.range.name} "
                    f"«{transaction.nomenclature.name}» на складе «{transaction.warehouse.name}»"
                ),
                payload=transaction,
            )
        )


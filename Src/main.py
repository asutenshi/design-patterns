import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Annotated, cast

import uvicorn
from fastapi import (
    Body,
    Depends,
    FastAPI,
    HTTPException,
    Path,
    Query,
    Request,
    Response,
)
from fastapi.openapi.models import Example
from fastapi.responses import JSONResponse
from Src.Core.abstract_report_factory import AbstractReportFactory
from Src.Core.entity_type import EntityType
from Src.Core.event_type import EventType
from Src.Core.exception import (
    ArgumentsException,
    OperationException,
    ReferencedEntityException,
)
from Src.Core.log_level import LogLevel
from Src.Core.log_subsystem import LogSubsystem
from Src.Core.named_entity import NamedEntity
from Src.Core.response_format import ResponseFormat
from Src.Core.table_export_format import TableExportFormat
from Src.Dtos.event_dto import EventDto
from Src.Dtos.filter_dto import FilterDto
from Src.Dtos.log_query_dto import LogQueryDto
from Src.Dtos.turnover_request_dto import TurnoverRequestDto
from Src.Logics.converter_factory import ConverterFactory
from Src.Logics.deserializer_factory import DeserializerFactory
from Src.Logics.entity_service import EntityService
from Src.Logics.log_service import LogService
from Src.Logics.logger_manager import LoggerManager
from Src.Logics.observer import Observer
from Src.Logics.prototype import Prototype
from Src.Logics.report_factory import ReportFactory
from Src.Logics.settings_manager import SettingsManager
from Src.Logics.storage_manager import StorageManager
from Src.Logics.turnover_service import TurnoverService


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
    """Загружает логгер, настройки и хранилище при старте приложения.

    Уже загруженные менеджеры не перезагружаются: так тесты и другой код запуска
    могут подготовить их заранее, например загрузить настройки из своего файла.
    """
    logger_manager = LoggerManager()
    if not logger_manager.is_loaded:
        logger_manager.load()
    settings_manager = SettingsManager()
    if not settings_manager.is_loaded:
        settings_manager.load()
    storage = StorageManager()
    if not storage.is_loaded:
        storage.load(settings_manager)
    yield


# Группы маршрутов в Swagger
_REPORTS_TAG = "Отчёты"
_ENTITIES_TAG = "Сущности"
_FILTER_TAG = "Фильтрация"
_LOGS_TAG = "Логирование"
_SETTINGS_TAG = "Настройки"

app = FastAPI(
    title="Ромашка",
    description="Автоматизация сети ресторанов «Ромашка»",
    version="0.1.0",
    lifespan=lifespan,
    openapi_tags=[
        {"name": _REPORTS_TAG, "description": "Отчёты по сущностям в разных форматах"},
        {"name": _ENTITIES_TAG, "description": "Создание, чтение, изменение и удаление доменных сущностей"},
        {"name": _FILTER_TAG, "description": "Отбор сущностей и записей журнала по условиям (шаблон «Прототип»)"},
        {"name": _LOGS_TAG, "description": "Просмотр, фильтрация, сортировка и выгрузка журнала логов"},
        {"name": _SETTINGS_TAG, "description": "Обновление параметров настроек приложения"},
    ],
)


def get_storage() -> StorageManager:
    """Зависимость маршрутов: хранилище доменных моделей."""
    return StorageManager()


def get_entity_service(storage: Annotated[StorageManager, Depends(get_storage)]) -> EntityService:
    """Зависимость маршрутов: сервис доменных сущностей поверх хранилища приложения."""
    return EntityService(storage)


def get_turnover_service(storage: Annotated[StorageManager, Depends(get_storage)]) -> TurnoverService:
    """Зависимость маршрутов: сервис оборотно-сальдовой ведомости поверх хранилища приложения."""
    return TurnoverService(storage)


def get_report_factory() -> AbstractReportFactory:
    """Зависимость маршрутов: фабрика отчётов с текущими настройками приложения."""
    return ReportFactory(SettingsManager().settings)


def get_settings_manager() -> SettingsManager:
    """Зависимость маршрутов: менеджер настроек приложения."""
    return SettingsManager()


def get_log_service() -> LogService:
    """Зависимость маршрутов: сервис выборки и выгрузки журнала логов."""
    return LogService(LoggerManager())


@app.middleware("http")
async def log_http_requests(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """Логирует каждый HTTP-запрос к Web API через шаблон «Наблюдатель».

    Ошибочные ответы со статусом 400 и выше и необработанные исключения пишутся с уровнем ERROR,
    успешные GET-запросы — с уровнем DEBUG, остальные успешные запросы — с уровнем INFO.

    :param request: Входящий HTTP-запрос.
    :param call_next: Передача запроса следующему обработчику.
    :return: HTTP-ответ маршрута.
    """
    try:
        response = await call_next(request)
    except Exception as ex:
        Observer.notify(
            EventDto(
                event_type=EventType.WEB_ERROR,
                subsystem=LogSubsystem.WEB,
                level=LogLevel.ERROR,
                message=f"{request.method} {request.url.path} -> 500: {ex}",
            )
        )
        raise

    is_error = response.status_code >= 400
    event_type = EventType.WEB_ERROR if is_error else EventType.WEB_REQUEST
    if is_error:
        level = LogLevel.ERROR
    elif request.method == "GET":
        level = LogLevel.DEBUG
    else:
        level = LogLevel.INFO

    Observer.notify(
        EventDto(
            event_type=event_type,
            subsystem=LogSubsystem.WEB,
            level=level,
            message=f"{request.method} {request.url.path} -> {response.status_code}",
        )
    )
    return response


@app.exception_handler(ArgumentsException)
async def handle_arguments_exception(_: Request, ex: ArgumentsException) -> JSONResponse:
    """Превращает ошибку некорректного аргумента в ответ 400."""
    return JSONResponse(status_code=400, content={"detail": str(ex)})


@app.exception_handler(OperationException)
async def handle_operation_exception(_: Request, ex: OperationException) -> JSONResponse:
    """Превращает ошибку выполнения операции в ответ 500."""
    return JSONResponse(status_code=500, content={"detail": str(ex)})


@app.exception_handler(ReferencedEntityException)
async def handle_referenced_entity_exception(_: Request, ex: ReferencedEntityException) -> JSONResponse:
    """Превращает запрет удалить или перекодировать связанную сущность в ответ 409 со списком ссылающихся."""
    return JSONResponse(status_code=409, content={"detail": str(ex), "referrers": list(ex.referrers)})


def _find_entity(storage: StorageManager, entity_type: EntityType, entity_id: uuid.UUID) -> NamedEntity:
    """Возвращает сущность из хранилища по типу и коду.

    :param storage: Хранилище, в котором ищется сущность.
    :param entity_type: Тип сущности.
    :param entity_id: Код сущности.
    :return: Найденная сущность.
    :raises HTTPException: 404, если сущности такого типа с таким кодом нет.
    """
    entity = storage.find(entity_type, entity_id)
    if entity is None:
        raise HTTPException(status_code=404, detail=f"Сущность {entity_type.value} с кодом {entity_id} не найдена")
    return entity


# Описание ответов отчёта для Swagger: тело зависит от формата, поэтому схема JSON не подходит
_REPORT_RESPONSES: dict[int | str, dict[str, str]] = {
    200: {"description": "Отчёт: Markdown и CSV — файлом на скачивание, остальные форматы — текстом"},
    404: {"description": "Сущность не найдена"},
}

# Параметры пути, общие для отчётов и CRUD по сущности
EntityTypePath = Annotated[
    EntityType, Path(description="Тип сущности: номенклатура, группа номенклатуры, единица измерения, склад или рецепт")
]
EntityIdPath = Annotated[uuid.UUID, Path(description="Код (идентификатор) сущности")]


@app.get(
    "/api/reports/{response_format}/{entity_type}/{entity_id}",
    summary="Отчёт по сущности в указанном формате",
    response_class=Response,
    responses=_REPORT_RESPONSES,
    tags=[_REPORTS_TAG],
)
def get_entity_report(
    response_format: Annotated[ResponseFormat, Path(description="Формат отчёта")],
    entity_type: EntityTypePath,
    entity_id: EntityIdPath,
    storage: Annotated[StorageManager, Depends(get_storage)],
    factory: Annotated[AbstractReportFactory, Depends(get_report_factory)],
) -> Response:
    """Формирует отчёт по сущности указанного типа и кода в указанном формате.

    :param response_format: Формат отчёта.
    :param entity_type: Тип сущности.
    :param entity_id: Код сущности.
    :param storage: Хранилище, в котором ищется сущность.
    :param factory: Фабрика, создающая отчёт нужного формата.
    :return: Содержимое отчёта: Markdown и CSV — файлом, остальные форматы — текстом.
    :raises HTTPException: 404, если сущности нет.
    """
    entity = _find_entity(storage, entity_type, entity_id)
    return factory.create(response_format).build(entity).to_response(f"{entity_type.value}-{entity.id}")


@app.get(
    "/api/reports/{entity_type}/{entity_id}",
    summary="Отчёт по сущности в формате из настроек",
    response_class=Response,
    responses=_REPORT_RESPONSES,
    tags=[_REPORTS_TAG],
)
def get_entity_default_report(
    entity_type: EntityTypePath,
    entity_id: EntityIdPath,
    storage: Annotated[StorageManager, Depends(get_storage)],
    factory: Annotated[AbstractReportFactory, Depends(get_report_factory)],
) -> Response:
    """Формирует отчёт по сущности указанного типа и кода в формате из настроек (``create_default``).

    :param entity_type: Тип сущности.
    :param entity_id: Код сущности.
    :param storage: Хранилище, в котором ищется сущность.
    :param factory: Фабрика, создающая отчёт в формате из настроек.
    :return: Содержимое отчёта: Markdown и CSV — файлом, остальные форматы — текстом.
    :raises HTTPException: 404, если сущности нет.
    """
    entity = _find_entity(storage, entity_type, entity_id)
    return factory.create_default().build(entity).to_response(f"{entity_type.value}-{entity.id}")


@app.get(
    "/api/get_report",
    summary="Отчёт по технологической карте по наименованию",
    response_class=Response,
    responses={404: {"description": "Карта не найдена"}},
    tags=[_REPORTS_TAG],
)
def get_report(
    recipe_name: Annotated[str, Query(description="Наименование карты, регистр не учитывается")],
    storage: Annotated[StorageManager, Depends(get_storage)],
    factory: Annotated[AbstractReportFactory, Depends(get_report_factory)],
    response_format: Annotated[ResponseFormat | None, Query(description="Формат отчёта, по умолчанию из настроек")] = None,
) -> Response:
    """Формирует отчёт по технологической карте в указанном формате.

    :param recipe_name: Наименование карты, регистр и пробелы по краям не учитываются.
    :param storage: Хранилище, в котором ищется карта.
    :param factory: Фабрика, создающая отчёт нужного формата.
    :param response_format: Формат отчёта, None — формат из настроек.
    :return: Содержимое отчёта: Markdown и CSV — файлом, остальные форматы — текстом.
    :raises HTTPException: 404, если карты с таким наименованием нет.
    """
    recipe = storage.find_recipe_by_name(recipe_name)
    if recipe is None:
        raise HTTPException(status_code=404, detail=f"Технологическая карта «{recipe_name}» не найдена")

    report = factory.create_default() if response_format is None else factory.create(response_format)
    return report.build(recipe).to_response(f"{EntityType.RECIPE.value}-{recipe.id}")


@app.get("/api/get_report_formats", summary="Форматы отчётов", tags=[_REPORTS_TAG])
def get_report_formats() -> list[ResponseFormat]:
    """Возвращает все форматы, в которых можно построить отчёт.

    Список берётся из перечисления ``ResponseFormat``: новый формат появляется здесь без правки маршрута.

    :return: Значения форматов в порядке объявления, например ``["txt", "markdown", ...]``.
    """
    return list(ResponseFormat)


# Ответы с ошибками, общие для маршрутов, которые меняют сущность
_NOT_FOUND_RESPONSE: dict[int | str, dict[str, str]] = {404: {"description": "Сущность не найдена"}}
_INVALID_DATA_RESPONSE: dict[int | str, dict[str, str]] = {
    400: {"description": "Некорректные данные, ссылка на неизвестную сущность, занятые код или наименование"},
}
_REFERENCED_RESPONSE: dict[int | str, dict[str, str]] = {
    409: {"description": "На сущность ссылаются другие сущности: удалять её и менять код нельзя"},
}

# Пример кода сущности в примерах тела запроса: вместо него подставляется код из хранилища
_EXAMPLE_ID = "3fa85f64-5717-4562-b3fc-2c963f66afa6"

# Примеры тела запроса для Swagger: по одному на каждый вид данных
_ENTITY_EXAMPLES: dict[str, Example] = {
    "warehouse": {
        "summary": "Склад или группа номенклатуры",
        "value": {"name": "Склад №3"},
    },
    "range": {
        "summary": "Единица измерения",
        "description": "Производная единица ссылается на базовую по коду; у базовой ``base`` равен null.",
        "value": {"name": "центнер", "factor": 100000, "base": {"id": _EXAMPLE_ID}},
    },
    "nomenclature": {
        "summary": "Номенклатура",
        "description": "Группа и единица измерения задаются ссылками на сущности хранилища.",
        "value": {
            "name": "Пастернак",
            "full_name": "Пастернак корневой",
            "group": {"id": _EXAMPLE_ID},
            "range": {"id": _EXAMPLE_ID},
            "type": "сырьё",
            "grams_per_base_unit": 1,
        },
    },
}

# Тело запроса: поля сущности в формате выгрузки (ConverterFactory)
EntityBody = Annotated[
    dict[str, object],
    Body(
        description=(
            "Поля сущности в формате выгрузки. Вложенные сущности хранилища задаются ссылкой "
            '``{"id": "<код>"}``, ``model_type`` у самой сущности можно не указывать.'
        ),
        openapi_examples=_ENTITY_EXAMPLES,
    ),
]


def _to_json(entity: NamedEntity) -> dict[str, object]:
    """Превращает сущность в словарь для ответа так же, как её выгружает хранилище.

    :param entity: Сущность хранилища.
    :return: Поля сущности в формате выгрузки.
    """
    return cast(dict[str, object], ConverterFactory().convert(entity))


@app.get("/api/entities/{entity_type}", summary="Список сущностей типа", tags=[_ENTITIES_TAG])
def get_entities(
    entity_type: EntityTypePath, storage: Annotated[StorageManager, Depends(get_storage)]
) -> list[dict[str, object]]:
    """Возвращает все сущности указанного типа.

    :param entity_type: Тип сущности.
    :param storage: Хранилище сущностей.
    :return: Сущности в формате выгрузки, в порядке добавления.
    """
    return [_to_json(entity) for entity in storage.entities(entity_type)]


@app.get(
    "/api/entities/{entity_type}/{entity_id}",
    summary="Сущность по коду",
    tags=[_ENTITIES_TAG],
    responses=_NOT_FOUND_RESPONSE,
)
def get_entity(
    entity_type: EntityTypePath, entity_id: EntityIdPath, storage: Annotated[StorageManager, Depends(get_storage)]
) -> dict[str, object]:
    """Возвращает сущность указанного типа по коду.

    :param entity_type: Тип сущности.
    :param entity_id: Код сущности.
    :param storage: Хранилище сущностей.
    :return: Сущность в формате выгрузки.
    :raises HTTPException: 404, если сущности нет.
    """
    return _to_json(_find_entity(storage, entity_type, entity_id))


@app.post(
    "/api/entities/{entity_type}",
    summary="Создать сущность",
    status_code=201,
    tags=[_ENTITIES_TAG],
    responses=_INVALID_DATA_RESPONSE,
)
def create_entity(
    entity_type: EntityTypePath, data: EntityBody, service: Annotated[EntityService, Depends(get_entity_service)]
) -> dict[str, object]:
    """Создаёт сущность указанного типа.

    Если в данных есть ``id``, он становится кодом сущности, иначе код создаётся автоматически.

    :param entity_type: Тип сущности.
    :param data: Поля сущности.
    :param service: Сервис доменных сущностей.
    :return: Созданная сущность в формате выгрузки.
    """
    return _to_json(service.create(entity_type, data))


@app.put(
    "/api/entities/{entity_type}/{entity_id}",
    summary="Заменить все поля сущности",
    tags=[_ENTITIES_TAG],
    responses={**_INVALID_DATA_RESPONSE, **_NOT_FOUND_RESPONSE, **_REFERENCED_RESPONSE},
)
def put_entity(
    entity_type: EntityTypePath,
    entity_id: EntityIdPath,
    data: EntityBody,
    storage: Annotated[StorageManager, Depends(get_storage)],
    service: Annotated[EntityService, Depends(get_entity_service)],
) -> dict[str, object]:
    """Полностью заменяет поля сущности: поля, которых нет в данных, не сохраняются.

    Без ``id`` в данных код не меняется. Другой ``id`` меняет код, но только у сущности,
    на которую никто не ссылается.

    :param entity_type: Тип сущности.
    :param entity_id: Текущий код сущности.
    :param data: Все поля сущности.
    :param storage: Хранилище, в котором проверяется, что сущность есть.
    :param service: Сервис доменных сущностей.
    :return: Изменённая сущность в формате выгрузки.
    :raises HTTPException: 404, если сущности нет.
    """
    _ = _find_entity(storage, entity_type, entity_id)
    return _to_json(service.put(entity_type, entity_id, data))


@app.patch(
    "/api/entities/{entity_type}/{entity_id}",
    summary="Изменить часть полей сущности",
    tags=[_ENTITIES_TAG],
    responses={**_INVALID_DATA_RESPONSE, **_NOT_FOUND_RESPONSE, **_REFERENCED_RESPONSE},
)
def patch_entity(
    entity_type: EntityTypePath,
    entity_id: EntityIdPath,
    data: EntityBody,
    storage: Annotated[StorageManager, Depends(get_storage)],
    service: Annotated[EntityService, Depends(get_entity_service)],
) -> dict[str, object]:
    """Изменяет только указанные поля сущности, остальные сохраняются.

    Значение поля заменяется целиком, в том числе вложенный объект. Код меняется по тем же правилам, что у PUT.

    :param entity_type: Тип сущности.
    :param entity_id: Текущий код сущности.
    :param data: Изменяемые поля сущности.
    :param storage: Хранилище, в котором проверяется, что сущность есть.
    :param service: Сервис доменных сущностей.
    :return: Изменённая сущность в формате выгрузки.
    :raises HTTPException: 404, если сущности нет.
    """
    _ = _find_entity(storage, entity_type, entity_id)
    return _to_json(service.patch(entity_type, entity_id, data))


@app.delete(
    "/api/entities/{entity_type}/{entity_id}",
    summary="Удалить сущность",
    status_code=204,
    tags=[_ENTITIES_TAG],
    responses={**_NOT_FOUND_RESPONSE, **_REFERENCED_RESPONSE},
)
def delete_entity(
    entity_type: EntityTypePath,
    entity_id: EntityIdPath,
    storage: Annotated[StorageManager, Depends(get_storage)],
    service: Annotated[EntityService, Depends(get_entity_service)],
) -> None:
    """Удаляет сущность при отсутствии блокирующих ссылок. Составы рецептов очищаются автоматически.

    :param entity_type: Тип сущности.
    :param entity_id: Код сущности.
    :param storage: Хранилище, в котором проверяется, что сущность есть.
    :param service: Сервис доменных сущностей.
    :raises HTTPException: 404, если сущности нет.
    """
    _ = _find_entity(storage, entity_type, entity_id)
    service.delete(entity_type, entity_id)


# Ответ с ошибкой в условиях фильтра
_INVALID_FILTER_RESPONSE: dict[int | str, dict[str, str]] = {
    400: {"description": "Некорректное тело запроса, неизвестный способ сравнения или недоступное поле в пути"},
}

# Примеры условий фильтра для Swagger
_FILTER_EXAMPLES: dict[str, Example] = {
    "name_like": {
        "summary": "Вхождение строки в наименование",
        "value": {"filters": [{"field_name": "name", "filter_type": "LIKE", "value": "Говядина"}]},
    },
    "nested_equals": {
        "summary": "Полное совпадение во вложенной модели",
        "description": "Путь через точку: номенклатура, у которой базовая единица — грамм.",
        "value": {"filters": [{"field_name": "range.base.name", "filter_type": "EQUALS", "value": "грамм"}]},
    },
    "collection": {
        "summary": "Поиск в коллекции",
        "description": "Для рецептов: карты, в составе которых есть картофель.",
        "value": {"filters": [{"field_name": "items.nomenclature.name", "filter_type": "EQUALS", "value": "Картофель"}]},
    },
}

# Тело запроса фильтра: список условий FilterDto
FilterBody = Annotated[
    dict[str, object],
    Body(
        description=(
            "Условия ``filters``: путь к полю через точку (``field_name``), способ сравнения ``EQUALS`` "
            "или ``LIKE`` (``filter_type``) и значение (``value``). Модель проходит фильтр, если выполнены "
            "все условия; условие выполнено, если совпало хотя бы одно значение по пути. Пустой список "
            "пропускает всё."
        ),
        openapi_examples=_FILTER_EXAMPLES,
    ),
]


@app.post(
    "/api/filter/{entity_type}",
    summary="Отбор сущностей типа по условиям",
    tags=[_FILTER_TAG],
    responses=_INVALID_FILTER_RESPONSE,
)
def filter_entities(
    entity_type: EntityTypePath, data: FilterBody, storage: Annotated[StorageManager, Depends(get_storage)]
) -> list[dict[str, object]]:
    """Возвращает сущности указанного типа, которые прошли все условия фильтра.

    Тело запроса десериализуется в ``FilterDto`` через единый механизм ``DeserializerFactory``,
    отбор выполняет ``Prototype``, а результат выгружается через ``ConverterFactory``.

    :param entity_type: Тип сущности.
    :param data: Условия фильтра в формате ``FilterDto``.
    :param storage: Хранилище сущностей.
    :return: Отобранные сущности в формате выгрузки, в порядке добавления.
    """
    filter_dto = DeserializerFactory().deserialize_as(FilterDto, data)
    prototype = Prototype(storage.entities(entity_type)).clone(filter_dto)
    return cast(list[dict[str, object]], ConverterFactory().convert(prototype.data))


# Примеры запроса ОСВ для Swagger
_TURNOVER_EXAMPLES: dict[str, Example] = {
    "october": {
        "summary": "ОСВ за октябрь по всем записям",
        "value": {"start": "2026-10-01", "end": "2026-10-31", "filters": []},
    },
    "warehouse": {
        "summary": "ОСВ за октябрь по одному складу",
        "value": {
            "start": "2026-10-01",
            "end": "2026-10-31",
            "filters": [{"field_name": "warehouse.name", "filter_type": "EQUALS", "value": "Склад ресторана"}],
        },
    },
    "no_period": {
        "summary": "ОСВ с первой записи по сегодняшний день",
        "value": {"filters": [{"field_name": "nomenclature.name", "filter_type": "EQUALS", "value": "Говядина"}]},
    },
}

# Тело запроса ОСВ: период и условия отбора записей журнала
TurnoverBody = Annotated[
    dict[str, object],
    Body(
        description=(
            "Период ``start`` и ``end`` в формате ``ГГГГ-ММ-ДД``, обе границы включительно и необязательны: "
            "без ``start`` — с первой отобранной записи, без ``end`` — по сегодняшний день. ``filters`` — "
            "условия отбора записей журнала в том же формате, что у фильтра сущностей "
            "(например, ``nomenclature.name`` или ``warehouse.name``)."
        ),
        openapi_examples=_TURNOVER_EXAMPLES,
    ),
]


@app.post(
    "/api/turnover",
    summary="Оборотно-сальдовая ведомость с фильтром",
    tags=[_REPORTS_TAG, _FILTER_TAG],
    responses={
        **_INVALID_FILTER_RESPONSE,
        500: {"description": "Единицу номенклатуры сменили после проведения записей: количества не сложить"},
    },
)
def get_turnover(
    data: TurnoverBody, service: Annotated[TurnoverService, Depends(get_turnover_service)]
) -> dict[str, object]:
    """Строит ОСВ: строка на пару «номенклатура + склад», количества в базовой единице номенклатуры.

    Тело запроса десериализуется в ``TurnoverRequestDto`` через ``DeserializerFactory``.
    Записи журнала отбирает ``Prototype`` по условиям запроса. Записи до начала периода дают остаток
    на начало, записи периода — приход и расход, записи после конца не учитываются.
    Сформированный отчёт сериализуется в словарь через ``ConverterFactory``.

    :param data: Период и условия отбора в формате ``TurnoverRequestDto``.
    :param service: Сервис ОСВ.
    :return: Период и строки ОСВ: начало, приход, расход, конец.
    """
    request_dto = DeserializerFactory().deserialize_as(TurnoverRequestDto, data)
    report = service.build(request_dto)
    return cast(dict[str, object], ConverterFactory().convert(report))


# Примеры запроса логов для Swagger
_LOG_QUERY_EXAMPLES: dict[str, Example] = {
    "all_newest": {
        "summary": "Все записи, новые сверху",
        "value": {"filters": [], "sort": {"field_name": "period", "direction": "DESC"}},
    },
    "crud_info": {
        "summary": "Только CRUD-операции уровня INFO",
        "value": {
            "filters": [
                {"field_name": "subsystem", "filter_type": "EQUALS", "value": "CRUD"},
                {"field_name": "level", "filter_type": "EQUALS", "value": "INFO"},
            ],
            "sort": {"field_name": "period", "direction": "ASC"},
        },
    },
    "errors": {
        "summary": "Все ошибки по подсистеме",
        "value": {
            "filters": [{"field_name": "level", "filter_type": "EQUALS", "value": "ERROR"}],
            "sort": {"field_name": "subsystem", "direction": "ASC"},
        },
    },
}

# Тело запроса логов: фильтр и необязательная сортировка
LogQueryBody = Annotated[
    dict[str, object],
    Body(
        description=(
            "Условия фильтрации ``filters`` в формате ``FilterDto`` и необязательная сортировка ``sort`` "
            "с полями ``field_name`` и ``direction`` со значением ``ASC`` или ``DESC``."
        ),
        openapi_examples=_LOG_QUERY_EXAMPLES,
    ),
]


@app.post(
    "/api/logs",
    summary="Журнал логов в JSON с фильтрацией и сортировкой",
    tags=[_LOGS_TAG],
    responses=_INVALID_FILTER_RESPONSE,
)
def get_logs(
    service: Annotated[LogService, Depends(get_log_service)],
    data: LogQueryBody | None = None,
) -> list[dict[str, object]]:
    """Возвращает записи журнала логов в формате JSON с фильтрацией и сортировкой.

    Отбор записей выполняет ``Prototype``, сортировку — универсальный ``Sorter``,
    а сериализацию — ``ConverterFactory``.

    :param service: Сервис работы с логами.
    :param data: Условия фильтрации и сортировки в формате ``LogQueryDto``.
    :return: Список записей лога в формате JSON.
    """
    query = DeserializerFactory().deserialize_as(LogQueryDto, data or {})
    entries = service.query(query)
    return cast(list[dict[str, object]], ConverterFactory().convert(entries))


# Описание ответов табличной выгрузки логов для Swagger
_LOG_EXPORT_RESPONSES: dict[int | str, dict[str, str]] = {
    200: {"description": "Лог: TXT и CSV отдаются файлом на скачивание, Markdown — текстом в браузере"},
    400: {"description": "Некорректные условия фильтрации или сортировки"},
}


@app.post(
    "/api/logs/{export_format}",
    summary="Выгрузка логов в TXT, CSV или Markdown",
    response_class=Response,
    tags=[_LOGS_TAG],
    responses=_LOG_EXPORT_RESPONSES,
)
def export_logs(
    export_format: Annotated[TableExportFormat, Path(description="Формат выгрузки лога: txt, csv или markdown")],
    service: Annotated[LogService, Depends(get_log_service)],
    data: LogQueryBody | None = None,
) -> Response:
    """Возвращает журнал логов в указанном табличном формате с фильтрацией и сортировкой.

    TXT и CSV отдаются файлом на скачивание, Markdown — текстом в браузере.

    :param export_format: Формат выгрузки.
    :param service: Сервис работы с логами.
    :param data: Необязательные условия фильтрации и сортировки.
    :return: HTTP-ответ с таблицей логов.
    """
    query = DeserializerFactory().deserialize_as(LogQueryDto, data or {})
    return service.export(export_format, query).to_response("logs")


# Примеры обновления настроек для Swagger
_SETTINGS_UPDATE_EXAMPLES: dict[str, Example] = {
    "format": {
        "summary": "Сменить формат отчётов по умолчанию",
        "value": {"response_format": "markdown"},
    },
    "boss": {
        "summary": "Сменить руководителя и наименование организации",
        "value": {"boss_name": "Сидоров Пётр Иванович", "organization": {"name": "Ромашка Плюс"}},
    },
}

SettingsUpdateBody = Annotated[
    dict[str, object],
    Body(
        description="Изменяемые поля настроек приложения; остальные поля сохраняются.",
        openapi_examples=_SETTINGS_UPDATE_EXAMPLES,
    ),
]


@app.patch(
    "/api/settings",
    summary="Изменить параметры настроек",
    tags=[_SETTINGS_TAG],
    responses={400: {"description": "Некорректные параметры настроек"}},
)
def patch_settings(
    data: SettingsUpdateBody,
    settings_manager: Annotated[SettingsManager, Depends(get_settings_manager)],
) -> dict[str, object]:
    """Обновляет указанные параметры загруженных настроек и публикует событие через ``Observer``.

    :param data: Словарь изменяемых полей настроек.
    :param settings_manager: Менеджер настроек.
    :return: Актуальная модель настроек в формате выгрузки.
    """
    updated = settings_manager.update(data)
    return cast(dict[str, object], ConverterFactory().convert(updated))


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8080)

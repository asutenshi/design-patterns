from typing import override

from Src.Core.abstract_observer import AbstractObserver
from Src.Dtos.event_dto import EventDto
from Src.Logics.storage_manager import StorageManager
from Src.Models.ingredient_model import IngredientModel
from Src.Models.nomenclature_model import NomenclatureModel
from Src.Models.recipe_model import RecipeModel


class RecipeCleanupObserver(AbstractObserver):
    """Готовит очищенные составы для одного запроса удаления номенклатуры."""

    _storage: StorageManager
    _request: EventDto
    updates: list[tuple[RecipeModel, RecipeModel]]

    def __init__(self, storage: StorageManager, request: EventDto) -> None:
        """Привязывает подписчика к хранилищу и событию текущей операции."""
        self._storage = storage
        self._request = request
        self.updates = []

    @override
    def handle(self, event: EventDto) -> None:
        """Собирает замены для затронутых карт, сохраняя исходные объекты для применения."""
        nomenclature = event.payload
        if event is not self._request or not isinstance(nomenclature, NomenclatureModel):
            return

        for recipe in self._storage.find_referrers(nomenclature.id):
            if not isinstance(recipe, RecipeModel):
                continue
            items = self._clean_items(recipe.items, nomenclature)
            updated = RecipeModel(
                recipe.name, recipe.result, recipe.output_quantity, recipe.cooking_time_minutes, recipe.steps, items
            )
            updated.id = recipe.id
            self.updates.append((recipe, updated))

    def _clean_items(self, items: list[IngredientModel], nomenclature: NomenclatureModel) -> list[IngredientModel]:
        """Убирает позицию из строк состава и из сохранённых оснований полуфабрикатов."""
        cleaned: list[IngredientModel] = []
        for item in items:
            if item.nomenclature.id == nomenclature.id:
                continue
            if item.contains(nomenclature):
                base = self._clean_items(list(item.base), nomenclature)
                item = IngredientModel(item.nomenclature, item.quantity, item.loss_ratio, base)
            cleaned.append(item)
        return cleaned

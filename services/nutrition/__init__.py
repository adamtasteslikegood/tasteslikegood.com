"""Per-serving nutrition computed from a recipe's ingredients (KAN-424).

Values come from USDA FoodData Central tables committed under ``data/``, never
from a model. ``calculator.compute`` is the whole contract: it either returns
per-serving figures or says why the recipe has none.
"""

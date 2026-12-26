# Backend Utility Scripts

This directory contains utility scripts for database maintenance, migrations, and testing.

## Available Scripts

### 📋 Recipe ID Consistency

#### `fix_recipe_ids.py`
**Purpose**: Fixes the dual-ID issue in existing recipes by ensuring `Recipe.data.id` matches `Recipe.id`.

**When to use**:
- After upgrading to the ID-consistency fix
- When migrating data from other sources
- If you suspect ID mismatches in your database

**Usage**:
```bash
cd Backend
python scripts/fix_recipe_ids.py
```

**What it does**:
1. Loads all recipes from the database
2. Checks if each recipe's `data.id` matches its database `id`
3. Updates mismatched recipes to use the database ID
4. Commits changes and reports results

**Output Example**:
```
INFO:__main__:Found 42 recipes to check
INFO:__main__:Fixing recipe 'Test Soup': DB id=ca55f18a..., data.id=test-r-222
INFO:__main__:✓ Updated 3 recipes with corrected IDs
```

**Safety**: 
- Uses transactions (auto-rollback on error)
- Logs all changes before committing
- Idempotent (safe to run multiple times)

---

#### `test_recipe_id_fix.py`
**Purpose**: Automated tests to verify the recipe ID consistency fix works correctly.

**When to use**:
- After applying the ID consistency fix
- Before deploying to production
- When verifying database migrations

**Usage**:
```bash
cd Backend
python scripts/test_recipe_id_fix.py
```

**Tests Performed**:
1. ✓ Recipe with existing ID preserves it
2. ✓ Recipe without ID gets a generated UUID
3. ✓ Updates maintain ID consistency

**Output Example**:
```
=== Running Recipe ID Consistency Tests ===

Test 1: Create recipe with existing ID
✓ Recipe created with consistent ID: test-recipe-123

Test 2: Create recipe without ID
✓ Recipe created with generated UUID: a7b3c4d5-e6f7-8g9h-0i1j-k2l3m4n5o6p7

Test 3: Update recipe maintains ID consistency
✓ Recipe updated with consistent ID: test-recipe-update

=== Test Results ===
Passed: 3
Failed: 0
```

**Exit Codes**:
- `0` - All tests passed
- `1` - One or more tests failed

---

### 🍽️ Recipe cuisine report (KAN-423)

`recipe_cuisine_report.py` lists the public recipes whose cuisine the metadata
engine has not decided yet and exits 1 while any remain. `db` mode (default)
reads the configured database; its docstring carries the equivalent SQL for
Cloud SQL Studio, since production's database is reachable only from inside
the VPC. `site <url>` reads a live site's sitemap and recipe pages from
outside, which also makes the site queue the fill for the undecided recipes.

### 🥗 Recipe nutrition (KAN-424)

`build_nutrition_table.py` rebuilds `services/nutrition/data/fdc_foods.json`
from the two pinned USDA FoodData Central downloads (SR Legacy 2018-04 and
Foundation Foods 2026-10), keeping only the foods `ingredient_map.json` names.
It verifies each zip's SHA-256 before reading it. `--cache <dir>` reuses
downloaded zips; `--check` rebuilds in memory and exits 1 when the committed
table differs. Run it after adding a food to the map.

Approved product records are pinned separately in `branded_foods.json`.
The Pacific Foods low-sodium broth label reports a 240 mL cup, not a gram
weight, so the calculator uses its volume basis. `supplemental_foods.json`
pins the CalorieKing aquafaba serving and cites the source URL.

The cooking assumptions count 10% of a frying bath and none of the liquid or
seasoning set aside for boiling or simmering. The affected ingredient lines
disclose the assumption on the page.

`RECIPE_NUTRITION_ENABLED` defaults off. Set it to `true` locally and restart
Flask to enable per-serving nutrition. Publication then stores the result,
and page reads repair missing or stale results. With the switch off, existing
rows stay dormant and recipe pages omit nutrition, including in JSON-LD.

`recipe_nutrition_report.py` lists which public recipes could show nutrition
and every reason the others would be skipped. `db` reads the configured
database. `db --write` also stores results and refuses to run with nutrition
off. Read-only reports work either way. `site <url>` reads a live site's
sitemap and public recipe API and computes with this checkout's tables. `dir <path>`
does the same over saved `<slug>.json` files. It exits 0 whenever the report
ran: a skipped recipe is a finding, not a failure.

## Adding New Scripts

When adding utility scripts to this directory:

1. **Use a descriptive name** that indicates purpose (e.g., `migrate_user_data.py`)
2. **Include a docstring** at the top explaining:
   - What the script does
   - When to use it
   - How to run it
3. **Use logging** instead of `print()` for output
4. **Handle errors gracefully** with try/except and db rollback
5. **Make it idempotent** when possible (safe to run multiple times)
6. **Add it to this README** with documentation

### Template

```python
#!/usr/bin/env python3
"""
Brief description of what this script does.

Longer explanation of when and why you'd use this script.

Usage:
    python scripts/script_name.py
"""

import sys
import logging
from pathlib import Path

backend_dir = Path(__file__).parent.parent
sys.path.insert(0, str(backend_dir))

from extensions import db
from app import app

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def main():
    """Main script logic."""
    with app.app_context():
        try:
            # Your code here
            db.session.commit()
            logger.info("✓ Success")
        except Exception as e:
            logger.error(f"✗ Error: {e}")
            db.session.rollback()
            return False
    return True


if __name__ == "__main__":
    success = main()
    sys.exit(0 if success else 1)
```

---

## Prerequisites

All scripts require:
- Python 3.8+
- Flask app context (access to database)
- Backend dependencies installed (`pip install -r requirements.txt`)
- Database configured (see `Backend/DATABASE_SETUP.md`)

## Running in Production

**⚠️ Important**: Always:
1. **Backup your database** before running migration scripts
2. **Test in a staging environment** first
3. **Run during low-traffic periods** if possible
4. **Monitor logs** during and after execution

## Related Documentation

- [docs/RECIPE_ID_FIX.md](../../docs/RECIPE_ID_FIX.md) - Details on the recipe ID consistency fix
- [Backend/DATABASE_SETUP.md](../DATABASE_SETUP.md) - Database configuration
- [Backend/README.md](../README.md) - Backend overview

---

**Questions?** See the project documentation in `docs/` or check `CONTRIBUTING.md`.

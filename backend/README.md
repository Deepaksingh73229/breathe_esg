# Breathe ESG Backend

Django REST API for carbon accounting data ingestion, normalization, and review.

## Architecture

```
apps/
├── core/           # Base models, mixins, utilities
├── organizations/  # Multi-tenancy root
├── facilities/     # Plant/office mapping
├── factors/        # Versioned emission factors
├── ingestion/      # Raw data pipeline (immutable)
├── activities/     # Golden records + review workflow
├── audit/          # Immutable audit trail
└── dashboard/      # Analytics aggregation
```

## Quick Start

```bash
# 1. Create virtual environment
python -m venv venv
source venv/bin/activate  # Windows: venv\Scripts\activate

# 2. Install dependencies
pip install -r requirements.txt

# 3. Setup environment
cp .env.example .env
# Edit .env with your database credentials

# 4. Create database
createdb breathe_esg

# 5. Run migrations
python manage.py migrate

# 6. Create superuser
python manage.py createsuperuser

# 7. Seed emission factors
python manage.py seed_factors

# 8. Run server
python manage.py runserver
```

## API Endpoints

| Endpoint | Description |
|----------|-------------|
| `POST /api/v1/ingestion/` | Upload data file |
| `GET /api/v1/activities/` | List activity records |
| `POST /api/v1/activities/{id}/approve/` | Approve record |
| `GET /api/v1/dashboard/summary/` | Dashboard summary |
| `GET /api/v1/factors/` | Browse emission factors |
| `GET /api/v1/audit/` | Audit log entries |

## Key Design Decisions

1. **Immutable Raw Data**: Uploaded files are stored with SHA-256 checksums. RawDataRow preserves exact source data.
2. **Versioned Factors**: Emission factors have effective dates. Historical records use historical factors.
3. **Append-Only Audit**: Every mutation creates an AuditLog entry. Logs are never deleted.
4. **Soft Deletion**: Business records are marked deleted but preserved for historical reporting.
5. **Multi-Tenancy**: Application-level isolation via Organization foreign keys.

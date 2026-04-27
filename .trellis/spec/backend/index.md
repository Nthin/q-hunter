# Backend Development Guidelines

> Best practices for backend development in this project.

---

## Overview

This directory contains backend conventions observed from the current FastAPI + SQLAlchemy + Pydantic codebase.

---

## Guidelines Index

| Guide | Description | Status |
|-------|-------------|--------|
| [Directory Structure](./directory-structure.md) | Actual `app/`, `gmtrade_bridge/`, service/API/domain layout | Filled |
| [Database Guidelines](./database-guidelines.md) | SQLAlchemy, startup DDL, query/session patterns, snapshot fingerprint contract | Filled |
| [Error Handling](./error-handling.md) | FastAPI boundary mapping, background failures, API response shape | Filled |
| [Quality Guidelines](./quality-guidelines.md) | Current repository standards and trading-runtime review checks | Filled |
| [Logging Guidelines](./logging-guidelines.md) | Python logging setup, levels, message style, sensitive data rules | Filled |

---

## Pre-Development Checklist

Before backend changes:

1. Identify the layer being touched: `app/api/`, `app/services/`, `app/db/`, `app/domain/`, `app/schemas/`, or `gmtrade_bridge/`.
2. Load the specific guideline file above for that layer/concern.
3. Preserve actual current contracts, especially API DTOs, SQLAlchemy session handling, candidate snapshot fingerprint behavior, and main-board A-share execution scope.
4. Use real existing examples from this repository rather than generic framework patterns.

## Quality Check

For backend changes, verify the change remains consistent with:

- API → service → DB/domain separation documented in `directory-structure.md`.
- SQLAlchemy/session/startup-DDL patterns documented in `database-guidelines.md`.
- API and background error behavior documented in `error-handling.md`.
- Logging and secret-handling practices documented in `logging-guidelines.md`.
- Trading/runtime constraints documented in `quality-guidelines.md`.

---

**Language**: All documentation should be written in **English**.

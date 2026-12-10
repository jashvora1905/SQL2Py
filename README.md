# SQL2Py — SQL to Python Compiler

**SQL2Py** is a browser-based SQL-to-Python compiler that translates SQL queries into executable Python code through a structured compiler pipeline.

It provides an interactive environment where users can write SQL queries, visualize compilation stages, inspect generated Python code, execute queries, and manage databases through a web-based workbench.

The project aims to make compiler design more interactive and demonstrate how high-level SQL statements can be transformed into executable Python instructions.

---

## Key Features

### 1. SQL-to-Python Compiler

SQL2Py implements a multi-stage compiler that translates SQL queries into Python code.

The compilation pipeline includes:

- **Lexical Analysis:** Converts SQL queries into tokens.
- **Syntax Analysis:** Parses tokens and constructs an Abstract Syntax Tree (AST).
- **Semantic Analysis:** Validates queries and resolves identifiers.
- **Optimization:** Applies query and expression optimizations.
- **Intermediate Code Generation:** Generates Three-Address Code (TAC).
- **Python Code Generation:** Converts intermediate code into executable Python.
- **Execution:** Executes the generated code and displays query results.

### 2. Interactive SQL Workbench

- Browser-based SQL editor.
- SQL syntax highlighting.
- Interactive query execution.
- Generated Python code preview.
- Compilation error reporting.
- Visual representation of compiler stages.
- Abstract Syntax Tree visualization.
- Intermediate code inspection.
- Query output and result display.
- Support for multiple SQL statements.

### 3. Database Management

- Create and manage databases.
- Create, modify, and delete tables.
- Insert, update, and delete records.
- Import CSV files as database tables.
- Manage multiple databases and tables.
- Maintain user-specific database workspaces.

### 4. SQL Language Support

SQL2Py supports a wide range of SQL statements and expressions.

| Category | Supported Features |
|---|---|
| Database | CREATE DATABASE, DROP DATABASE, USE, SHOW DATABASES |
| Tables | CREATE TABLE, DROP TABLE, ALTER TABLE, TRUNCATE |
| Data Manipulation | INSERT, UPDATE, DELETE |
| Queries | SELECT, DISTINCT, WHERE, GROUP BY, HAVING |
| Joins | INNER, LEFT, RIGHT, FULL OUTER, CROSS |
| Subqueries | Scalar subqueries, IN, EXISTS, derived tables |
| CTEs | WITH clauses |
| Set Operations | UNION, INTERSECT, EXCEPT |
| Aggregations | COUNT, SUM, AVG, MIN, MAX |
| Expressions | CASE, CAST, BETWEEN, LIKE, IS NULL |
| Functions | UPPER, LOWER, TRIM, CONCAT, ROUND, ABS, COALESCE and more |

Additional supported capabilities include:

- Primary key and unique constraints.
- NOT NULL and DEFAULT constraints.
- Column and table aliases.
- ORDER BY.
- LIMIT and OFFSET.
- Views.
- EXPLAIN statements.
- SQL NULL semantics.

### 5. User Authentication

SQL2Py includes an integrated user authentication system.

- User registration and login.
- Secure password hashing using PBKDF2-HMAC-SHA256 with individual salts.
- Session-based authentication.
- User-specific database workspaces.
- Separate user data management.

### 6. Admin Dashboard

An integrated administrative dashboard provides insights into application usage and user activity.

**Dashboard analytics include:**

| Metric | Description |
|---|---|
| Total Users | Total registered accounts |
| Active Sessions | Currently valid user sessions |
| Query Executions | Number of query execution requests |
| Workspaces | User workspace information |
| User Overview | Registered usernames and signup dates |
| Last Login | Most recent recorded login |
| Login History | Recent successful login activity |
| Query Activity | Recent query execution records |

Additional capabilities:

- Search registered users.
- Monitor user registrations.
- Review login activity.
- Track query usage.
- Server-side admin access protection.

---

## Compiler Architecture

SQL2Py follows a structured compiler architecture:

```text
              SQL Query
                  |
                  v
           Lexical Analysis
                  |
                  v
           Syntax Analysis
                  |
                  v
       Abstract Syntax Tree
                  |
                  v
          Semantic Analysis
                  |
                  v
              Optimizer
                  |
                  v
       Three-Address Code
                  |
                  v
       Python Code Generator
                  |
                  v
          Query Execution
                  |
                  v
          Output / Results
```

Each stage performs a specific transformation, making the compilation process easier to understand, inspect, and debug.

---

## Technology Stack

| Component | Technology |
|---|---|
| Programming Language | Python |
| Compiler Design | Custom SQL Compiler |
| Frontend | HTML, CSS, JavaScript |
| Backend | Python |
| Web Server | Python ThreadingHTTPServer |
| Authentication | PBKDF2-HMAC-SHA256 |
| Data Management | JSON and File-based Storage |
| Version Control | Git and GitHub |

The core compiler is implemented using Python's standard library.

---

## Project Structure

```text
SQL2Py/
│
├── sql2py/
│   ├── __init__.py
│   ├── lexer.py
│   ├── parser.py
│   ├── ast_nodes.py
│   ├── semantic.py
│   ├── optimizer.py
│   ├── ir.py
│   ├── codegen.py
│   ├── compiler.py
│   ├── statements.py
│   ├── table.py
│   ├── catalog.py
│   ├── auth.py
│   ├── web.py
│   ├── errors.py
│   ├── __main__.py
│   │
│   └── static/
│       ├── landing.html
│       ├── login.html
│       ├── index.html
│       └── admin.html
│
├── tests/
└── README.md
```

---

## Try SQL2Py

Experience SQL2Py directly through the live web application:

**[Launch SQL2Py](https://sql2py-483024068602.asia-south1.run.app/)**

Create an account or log in to access the SQL-to-Python compiler and explore its features directly in your browser.

No local installation or configuration is required.

## Future Enhancements

Potential areas of improvement include:

- Support for additional SQL constructs.
- Window functions and advanced analytical queries.
- Improved query optimization techniques.
- Query history and saved SQL scripts.
- Export generated Python code.
- Enhanced compiler visualization.
- More detailed usage analytics.
- Improved database management capabilities.

---

## Project Information

| Attribute | Details |
|---|---|
| Project Name | SQL2Py |
| Project Type | SQL-to-Python Compiler |
| Domain | Compiler Design / Software Development |
| Primary Language | Python |
| Frontend | HTML, CSS, JavaScript |
| Developer | Jash Vora |

---

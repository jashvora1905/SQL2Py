"""Shows every compiler phase for a few statements - handy for the final demo.
Run:  python demo.py
"""
import glob
import os

from sql2py import (Catalog, CompileError, compile_sql, describe, format_outcome, run_script,
                    table_from_csv)

HERE = os.path.dirname(os.path.abspath(__file__))
cat = Catalog()
cat.create_database("main")
cat.use("main")
for f in sorted(glob.glob(os.path.join(HERE, "data", "*.csv"))):
    cat.add_table(table_from_csv(f))

print("=" * 78)
print("1. One SELECT, every phase")
print("=" * 78)
res = compile_sql("""SELECT e.dept, COUNT(*) AS headcount, AVG(e.salary) AS avg_salary
                     FROM employees e JOIN departments d ON e.dept = d.dept_name
                     WHERE e.age BETWEEN 25 AND 40 AND 1 = 1
                     GROUP BY e.dept HAVING COUNT(*) >= 2 ORDER BY avg_salary DESC""", cat)
print(describe(res))
print(format_outcome(res.execute()), "\n")

SCRIPT = """
CREATE DATABASE IF NOT EXISTS shop;
USE shop;
CREATE TABLE IF NOT EXISTS products (id INT PRIMARY KEY, name VARCHAR(30) NOT NULL, price DECIMAL(8,2) DEFAULT 0, stock INT);
DELETE FROM products;
INSERT INTO products (id, name, price, stock) VALUES (1, 'Pen', 1.5, 100), (2, 'Notebook', 4.25, 40), (3, 'Bag', 30, NULL);
UPDATE products SET price = price * 1.1 WHERE id <= 2;
DESCRIBE products;
SELECT name, price FROM products WHERE price > (SELECT AVG(price) FROM products) ORDER BY price DESC;
INSERT INTO products VALUES (1, 'Duplicate', 1, 1);
"""
print("=" * 78)
print("2. A script: databases, tables, INSERT / UPDATE, subquery, and a constraint error")
print("=" * 78)
for step in run_script(SCRIPT, cat):
    print(">>", " ".join(step.sql.split())[:100])
    print(format_outcome(step.outcome) if step.outcome else step.error.format(step.sql), "\n")
cat.drop_database("shop")
cat.use("main")

print("=" * 78)
print("3. Invalid statements -> errors from different phases")
print("=" * 78)
for sql in ["SELECT name FROM employees WHERE age > 'thirty'",
            "SELECT dept, name, COUNT(*) FROM employees GROUP BY dept",
            "SELECT nme FROM employees",
            "SELECT customer FROM orders o JOIN customers c ON o.customer = c.customer",
            "SELECT name FROM employees WHERE",
            "SELECT name FROM employees WHERE age > @"]:
    try:
        compile_sql(sql, cat)
    except CompileError as e:
        print(e.format(sql), "\n")

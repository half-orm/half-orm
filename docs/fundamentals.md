# halfORM Fundamentals

This page covers the core concepts that underpin halfORM's design and behavior. Understanding these fundamentals is essential for working effectively with halfORM across all use cases.

!!! tip "When to Read This"
    - Before diving into complex queries or relationships
    - When you need to understand halfORM's philosophy
    - As a reference for core concepts mentioned throughout the documentation
    - **Required reading** before the [predicate algebra](./half-an-hour.md#9-predicate-algebra-5-min) and [foreign keys](./half-an-hour.md#8-foreign-keys-composing-predicates-across-tables-10-min) sections of the half-an-hour guide

## Core Philosophy

### Database-First Approach

halfORM takes a **database-first** approach where your PostgreSQL schema is the source of truth:

```sql
-- ✅ halfORM approach: Schema exists, code adapts
-- 1. Design schema in SQL
CREATE DATABASE blog_tutorial;
CREATE SCHEMA blog;
CREATE TABLE blog.author (
    id         serial PRIMARY KEY,
    first_name text NOT NULL,
    last_name  text NOT NULL,
    email      text UNIQUE NOT NULL,
    bio        text,
    birth_date date,
    is_active  boolean NOT NULL DEFAULT true
);
CREATE TABLE blog.post (
    id           serial PRIMARY KEY,
    title        text NOT NULL,
    content      text,
    author_id    integer REFERENCES blog.author(id),
    view_count   integer NOT NULL DEFAULT 0,
    published_at timestamptz,
    is_published boolean NOT NULL DEFAULT false
);
CREATE TABLE blog.comment (
    id          serial PRIMARY KEY,
    content     text NOT NULL,
    post_id     integer REFERENCES blog.post(id),
    author_id   integer REFERENCES blog.author(id),
    is_approved boolean NOT NULL DEFAULT false
);
```

The examples on this page use these three tables.

And then:

```python
# 2. Connect and use immediately
from half_orm.model import Model
blog = Model('blog_tutorial')
Author = blog.get_relation_class('blog.author')  # Adapts to your schema
```

**Benefits:**

- No schema migrations to manage
- Leverage full PostgreSQL feature set
- Easy integration with existing databases
- Database evolution independent of code

!!! note "`get_relation_class` defines a class; it does not look one up"
    `get_relation_class()` is how you get the class of a relation to subclass
    or to use, in a script or in a project without a generated package. In a
    project managed by [half-orm-dev](https://half-orm.github.io/half-orm-dev/),
    the generated modules already hold one class per relation, with your
    business methods: import those. Calling `get_relation_class()` from
    business code, with a relation name read at run time, bypasses that model
    and the methods it carries. To walk the foreign keys of a relation, use
    its `Fkeys` aliases.

### SQL Transparency

halfORM generates SQL that you can inspect and understand:

```python
query = Author(is_active=True)

# See exactly what SQL will be executed
query.ho_mogrify()  # Sets the object to print the SQL when executed (debugging purpose)

# Execute when ready
results = list(query.ho_select('last_name', order_by='last_name'))
# Output (abridged):
# select r1."last_name" from "blog"."author" as r1
# where (r1."is_active" = true::bool) order by "last_name"
```

**Benefits:**

- No hidden query magic
- Learning opportunity

## Query Execution Model

### Declarative Programming

halfORM follows a **declarative programming model** where you build query intentions first, then execute them when needed:

```python
from half_orm.model import Model

blog = Model('blog_tutorial')
Author = blog.get_relation_class('blog.author')

# 🎯 Declaration phase - no SQL executed yet
authors = Author(is_active=True)
gmail_authors = Author(email=('ilike', '%@gmail.com'))
active_gmail_authors = authors & gmail_authors

# ⚡ Execution phase - SQL runs now
for author in active_gmail_authors.ho_select(order_by='last_name'):  # Query executes here
    print(author['first_name'])

# Alternative execution methods
author_list = list(active_gmail_authors)  # Executes here
author_count = active_gmail_authors.ho_count()  # Executes here
```

Ordering, `limit` and `offset` are arguments of the executor
(`ho_select(order_by=..., limit=..., offset=...)`): they shape one result,
and leave the predicate as it is.

### Lazy Evaluation

Queries are **lazy** - they only execute when you actually need the data:

```python
# These build intentions (no SQL executed)
authors = Author(is_active=True)
posts = Post(is_published=True)
comments = Comment(is_approved=True)

# These execute SQL
list(authors)           # SELECT executed
for post in posts.ho_select(order_by='published_at desc'):  # SELECT executed
    pass
posts.ho_count()        # COUNT executed
posts.ho_is_empty()     # EXISTS executed
next(posts.ho_select(limit=1), None)  # SELECT ... LIMIT 1 executed
```

### Method Categories: Builders vs Executors

halfORM methods fall into two distinct categories:

#### 🔧 **Query Builders** (Lazy - Return new relation objects)

The builders are the constructor, the set operators and foreign key
navigation (`post.fk_author()`, see [FKey](api/fkey.md)). Each returns a
new predicate; none runs SQL.

```python
# These build query intentions without executing SQL
active = Author(is_active=True)                  # Constructor: a predicate
gmail = Author(email=('ilike', '%@gmail.com'))
query = active & gmail                           # Set operators: &, |, -
not_gmail = active - gmail
```

#### ⚡ **Query Executors** (Eager - Execute SQL immediately)

```python
# These methods execute SQL and return results
results = query.ho_select('last_name', 'email')  # Returns generator - SQL executes on iteration
count = query.ho_count()                         # Returns int - SQL executes NOW
empty = query.ho_is_empty()                      # Returns bool - SQL executes NOW
```

Ordering and pagination are arguments of the executor, not builders: they
shape the result of one execution and do not change the predicate, so the
same `query` can be counted, ordered another way or paginated without being
rebuilt (see [A Relation Is a Predicate](essays/relation-as-predicate.md#consequence-4-deferred-execution-with-a-short-list-of-terminals)).

```python
page_2 = query.ho_select('last_name', 'email',
                         order_by='last_name, first_name', limit=10, offset=10)

# ❌ IMPORTANT: Once executed, you hold rows, not a relation
results = Author().ho_select('last_name')   # This is a generator of dicts
# results & gmail  # ❌ ERROR! A generator is not a predicate
```

*Changed in version 1.0.0: `ho_order_by()`, `ho_limit()` and `ho_offset()`
no longer exist; pass `order_by`, `limit` and `offset` to `ho_select()` (see
[Breaking changes](breaking-changes.md)).*

#### 🔄 **The Right Pattern**

```python
# ✅ Build the predicate first
query = Author(is_active=True) & Author(email=('ilike', '%@gmail.com'))

# Then execute, choosing order and size of the result
for author in query.ho_select('last_name', 'email', order_by='last_name desc', limit=10):
    print(f"{author['last_name']}: {author['email']}")
```

### The Singleton Pattern

A singleton is defined when all the columns of the primary key, or of a
unique not-null key, are set with the '=' comparator. No database query is
performed: the check is purely on the intention (the constraints set on the
relation object).

When a method must operate on exactly one row, use the `@singleton`
decorator or `ho_assert_is_singleton()`:

```python
from half_orm.relation import singleton

class Author(blog.get_relation_class('blog.author')):
    Fkeys = {'rfk_posts': '_reverse_fkey_blog_tutorial_blog_post_author_id'}

    @singleton
    def publish_all_drafts(self):
        """Publishes all draft posts for this specific author."""
        self.rfk_posts(is_published=False).ho_update(is_published=True)
```

Each guarantee that `self` defines a singleton, raising `NotASingletonError` otherwise:

```python
# ✅ email is UNIQUE NOT NULL: one author at most → method executes
Author(email='alice@example.com').ho_assert_is_singleton().ho_delete()

# ❌ is_active is not a key: not a singleton → NotASingletonError
Author(is_active=True).ho_assert_is_singleton().ho_delete()
```

Keep building query intentions rather than forcing early execution:

## Object-as-Filter Pattern

### The Core Concept

In halfORM a Relation object is a predicate. **The object IS the filter**. When you create a relation instance with parameters, you're defining a subset of rows:

```python
# These are all "filters" - they represent subsets of data
all_authors = Author()                           # All authors
active_authors = Author(is_active=True)          # Only active authors
gmail_authors = Author(email=('ilike', '%@gmail.com'))  # Only Gmail users
young_authors = Author(birth_date=('>', '1990-01-01'))  # Born after 1990
```

### Constraint Syntax

halfORM supports two forms of constraints:

#### 1. Single Value (Exact Match)
```python
# These create equality constraints
Author(first_name='John')     # WHERE first_name = 'John'
Author(is_active=True)        # WHERE is_active = TRUE
Post(view_count=25)           # WHERE view_count = 25
```

#### 2. Tuple (Operator, Value)
```python
# These create custom comparison constraints
Post(view_count=('>', 100))         # WHERE view_count > 100
Author(first_name=('ilike', 'j%'))  # WHERE first_name ILIKE 'j%'

# Range queries using set operations
eighties_born = Author(birth_date=('>=', '1980-01-01')) & Author(birth_date=('<=', '1990-01-01'))
# WHERE birth_date >= '1980-01-01' AND birth_date <= '1990-01-01'
```

### Common Operators

| Operator | SQL Equivalent | Example | Description |
|----------|----------------|---------|-------------|
| `=` (default) | `=` | `Author(first_name='John')` | Exact equality |
| `('>', value)` | `>` | `Post(view_count=('>', 100))` | Greater than |
| `('<', value)` | `<` | `Author(birth_date=('<', '1990-01-01'))` | Less than |
| `('>=', value)` | `>=` | `Post(view_count=('>=', 50))` | Greater than or equal |
| `('<=', value)` | `<=` | `Author(birth_date=('<=', '2000-01-01'))` | Less than or equal |
| `('!=', value)` | `!=` | `Author(is_active=('!=', False))` | Not equal |
| `('like', pattern)` | `LIKE` | `Author(first_name=('like', 'John%'))` | Case-sensitive pattern |
| `('ilike', pattern)` | `ILIKE` | `Author(email=('ilike', '%@gmail.com'))` | Case-insensitive pattern |
| `('in', list)` | `IN` | `Author(id=('in', [1, 2, 3]))` | Value in list |

!!! tip
    See the official PostgreSQL documentation for
    [comparison operators](https://www.postgresql.org/docs/current/static/functions-comparison.html) or [pattern matching operators (like or POSIX regular expression)](https://www.postgresql.org/docs/current/static/functions-matching.html).

### Range Queries with Set Operations

Since halfORM uses set operations for range queries, combine multiple conditions with `&`:

```python
# Birth date range: born in the 1980s
eighties_born = Author(birth_date=('>=', '1980-01-01')) & Author(birth_date=('<', '1989-12-31'))

# Date range: posts from 2024
posts_2024 = Post(published_at=('>=', '2024-01-01')) & Post(published_at=('<=', '2024-12-31'))

# View count range: moderate popularity
moderate_posts = Post(view_count=('>=', 10)) & Post(view_count=('<=', 100))

# ID range: specific subset of authors
author_subset = Author(id=('>=', 10)) & Author(id=('<=', 50))
```

## NULL vs None: A Crucial Distinction

halfORM makes an important distinction between `None` (Python) and `NULL` (SQL) that can be confusing but is essential for correct usage:

### None means "not provided", in every method

`None` is the default value of a Python variable: halfORM never reads it as
a value, `NULL` or any other. The rule is the same everywhere:

| Where `None` is given | What happens |
|---|---|
| A predicate: `Author(bio=None)` | No constraint on `bio`: same as `Author()` |
| `ho_insert`: `Author(..., bio=None).ho_insert()` | `bio` is left out of the `INSERT`: its `DEFAULT` applies |
| `ho_update`: `Author(id=1).ho_update(bio=None)` | `bio` is left unchanged |

To use SQL NULL, write the `NULL` sentinel: `Author(bio=NULL)`,
`Author(id=1).ho_update(bio=NULL)`. When every value given to `ho_update`
is `None`, nothing is written; the `half_orm.relation` logger says so at
`DEBUG` level.

### Reading NULL, writing NULL

The trap is in the round trip. `ho_select` returns `None` for a NULL column,
as psycopg does; but that `None`, passed back to `ho_update`, clears
nothing, and the old value stays in place. The same goes for a JSON `null`
sent by a client to clear a field.

What you read as `None` is NULL; to write NULL, use `NULL`. When a payload
uses `null` to mean "clear this field", map it explicitly, for the fields
the client actually sent:

```python
from half_orm.null import NULL

payload = {'bio': None, 'email': 'alice@example.com'}  # parsed JSON
Author(id=1).ho_update(**{
    key: NULL if value is None else value
    for key, value in payload.items()
})
# UPDATE ... SET bio = NULL, email = 'alice@example.com' WHERE id = 1
```

Leave the mapping out when `None` means "not sent": the fields left at
`None` are then simply not touched, which is what a partial update wants.

### Python None vs SQL NULL

```python
from half_orm.model import Model
from half_orm.null import NULL  # ⚠️ Crucial import!

blog = Model('blog_tutorial')
Author = blog.get_relation_class('blog.author')

# ❌ COMMON MISTAKE: Using None to represent NULL
person_none = Author(bio=None)  # ✖️ Has NO EFFECT!
print(person_none.ho_is_set())  # → False (no filter applied)

# ✅ CORRECT: Using NULL for SQL NULL values  
person_null = Author(bio=NULL)  # ✅ Filters people with bio = NULL
print(person_null.ho_is_set())  # → True (filter applied)
```

### Different Behaviors

#### 1. None disables the field
```python
# None = "ignore this field"
author = Author(first_name='Alice', bio=None)
# Equivalent to:
author = Author(first_name='Alice')  # bio completely ignored
```

#### 2. NULL activates an SQL filter
```python
# NULL = "filter by NULL in SQL"
authors_without_bio = Author(bio=NULL)
# Generates: SELECT * FROM author WHERE bio IS NULL

authors_with_bio = Author(bio=('is not', NULL))  
# Generates: SELECT * FROM author WHERE bio IS NOT NULL
```

### Practical Examples

```python
from half_orm.null import NULL

# ✅ Find authors without biography
authors_no_bio = Author(bio=NULL)
# SQL: WHERE bio IS NULL

# ✅ Find authors with a biography
authors_with_bio = Author(bio=('is not', NULL))
# SQL: WHERE bio IS NOT NULL

# ✅ Create an author without biography
new_author = Author(
    first_name='Bob',
    last_name='Smith', 
    email='bob@example.com',
    bio=NULL  # Inserts NULL in database
).ho_insert()

# ❌ Incorrect attempt
incomplete_query = Author(bio=None)  # Has no filtering effect!
```

### Comparators with NULL

Only `is` and `is not` are allowed with `NULL`:

```python
# ✅ Valid comparators with NULL
Author(bio=NULL)              # Automatically translated to ('is', NULL)
Author(bio=('is', NULL))      # Explicit
Author(bio=('is not', NULL))  # Negation

# ❌ Invalid comparators with NULL
Author(bio=('=', NULL))       # ✖️ ValueError!
Author(bio=('like', NULL))    # ✖️ ValueError!
```

### Common Use Cases

#### Filtering incomplete data
```python
# Authors with complete profiles (all fields filled)
complete_profiles = Author(
    bio=('is not', NULL),
    birth_date=('is not', NULL)
)

# Posts without excerpt (need to be completed)
posts_need_excerpt = Post(
    excerpt=NULL,
    is_published=True
)
```

#### Inserting with NULL values
```python
# Create a draft post (some fields NULL)
draft_post = Post(
    title='Draft',
    content='Work in progress...',
    published_at=NULL,  # Not yet published
    excerpt=NULL        # No excerpt yet
).ho_insert()
```

#### Updating with NULL
```python
# Unpublish a post (set published_at to NULL)
post = Post(id=42)
post.ho_update(
    is_published=False,
    published_at=NULL  # Reset to NULL
)
```

### Best Practices

1. **Always import NULL** when working with NULL values:
   ```python
   from half_orm.null import NULL
   ```

2. **Use None for "not provided"** (no constraint, column left out or unchanged):
   ```python
   # Search all authors (ignore email field)
   all_authors = Author(email=None)  # email ignored
   ```

3. **Use NULL for SQL NULL values**:
   ```python
   # Search authors without email
   authors_no_email = Author(email=NULL)  # email IS NULL
   ```

4. **Understand the intent**:
   - `field=None` → "I don't want to filter on this field"
   - `field=NULL` → "I want to filter rows where this field is NULL"

### Common Mistakes to Avoid

```python
# ❌ Error: Using None instead of NULL
def find_incomplete_authors():
    return Author(bio=None)  # ✖️ Returns ALL authors!

# ✅ Correct: Using NULL for missing values  
def find_incomplete_authors():
    return Author(bio=NULL)  # ✅ Returns authors without bio

# ❌ Error: Mixing None and NULL intentions
person = Author(
    first_name='Alice',
    bio=None,        # ✖️ Ignored
    email=NULL       # ✅ Filters email IS NULL
)
# This query searches for Alice with email NULL, ignores bio

# ✅ Correct: Be consistent with intention
person = Author(
    first_name='Alice',
    bio=NULL,        # ✅ bio IS NULL  
    email=NULL       # ✅ email IS NULL
)
```

!!! warning "Common Trap"
    `Author(bio=None)` does NOT filter authors without biography! 
    
    To filter NULL values, always use `Author(bio=NULL)`.

!!! tip "Memory Aid"
    - **None** = Python = "ignore this field in the query"
    - **NULL** = SQL = "filter NULL values in database"

This distinction reflects halfORM's database-first philosophy: SQL concepts (like NULL) are preserved and distinct from Python concepts (like None).

## Relations as Python Sets

### Set Theory in halfORM

halfORM Relations behave like mathematical sets, supporting all standard set operations:

```python
Author = blog.get_relation_class('blog.author')

# Define some author sets
all_authors = Author()
active_authors = Author(is_active=True)
gmail_authors = Author(email=('ilike', '%@gmail.com'))
old_authors = Author(birth_date=('<', '1980-01-01'))
```

### Set Operations

```python
# Union (OR) - authors that are active OR use gmail
active_or_gmail = active_authors | gmail_authors

# Intersection (AND) - authors that are active AND use gmail  
active_gmail = active_authors & gmail_authors

# Difference - active authors who don't use gmail
active_not_gmail = active_authors - gmail_authors

# Complement - non-active authors
inactive_authors = -active_authors

# Symmetric difference - authors that are either active OR use gmail, but not both
either_but_not_both = active_authors ^ gmail_authors
```

### Set Membership and Equality

```python
# Membership testing
young_authors = Author(birth_date=('>', '1990-01-01'))
alice = Author(email='alice@example.com')
if alice in young_authors:
    print("Alice is young")

# Set equality and comparison  
tech_authors = Author(bio=('ilike', '%tech%'))
if active_authors == tech_authors:
    print("All active authors are tech-focused")

# Subset testing
if young_authors <= all_authors:  # young_authors ⊆ all_authors
    print("Young authors are a subset of all authors")
```

## Schema Requirements

### Explicit Schema Names

halfORM always requires the full `schema.table` format, even for tables in PostgreSQL's default `public` schema:

```python
# ✅ Correct - always include schema name
Author = blog.get_relation_class('blog.author')
Product = blog.get_relation_class('inventory.products')
User = blog.get_relation_class('public.users')  # Even for public schema

# ❌ Wrong - will raise MissingSchemaInName error
Author = blog.get_relation_class('author')
User = blog.get_relation_class('users')
```

**Why explicit schemas?**
- Prevents ambiguity when tables exist in multiple schemas
- Makes code more maintainable and clear
- Enforces best practices for database organization

### PostgreSQL Metadata Integration

halfORM leverages PostgreSQL's rich metadata system:

```python
# Comments become part of the relation documentation
Author = blog.get_relation_class('blog.author')
print(Author())  # Shows table and column comments

# Constraints are automatically detected
print(Author()._ho_pkey)  # Primary key columns
print(Author()._ho_ukeys)  # Unique constraints
print(Author()._ho_fkeys)  # Foreign key relationships
```

## Method Naming Convention

### The ho_ Prefix

All halfORM-Relation specific methods use the `ho_` prefix to avoid conflicts with business methods:

```python
# halfORM methods (always prefixed)
author.ho_insert()      # Insert record
author.ho_update()      # Update record
author.ho_delete()      # Delete record
author.ho_count()       # Count records
author.ho_select()      # Select: columns, order_by, limit, offset
author.ho_is_empty()    # Check if result set is empty

class Author(blog.get_relation_class('blog.author')):
    def count(self):
        # ...
    def select(self):
        # ...
```

**Benefits:**

- No conflicts with method names
- Clear distinction between halfORM operations and business logic
- Consistent API across all relation classes

## Database-First Strategy

### When to Use SQL Views

When halfORM queries become too complex, consider creating database views:

```sql
-- Instead of complex halfORM queries, create a view
CREATE VIEW blog.author_stats AS
SELECT 
    a.*,
    COUNT(p.id) as post_count,
    COUNT(c.id) as comment_count,
    AVG(p.view_count) as avg_post_views
FROM blog.author a
LEFT JOIN blog.post p ON a.id = p.author_id  
LEFT JOIN blog.comment c ON a.id = c.author_id
GROUP BY a.id;
```

```python
# Then use the view in halfORM
AuthorStats = blog.get_relation_class('blog.author_stats')

# Simple and efficient
top_authors = AuthorStats(post_count=('>', 5)).ho_select(
    order_by='avg_post_views desc', limit=10)
```

### When to Use SQL Functions

For complex calculations, use PostgreSQL functions:

```sql
-- Create a function for complex business logic
CREATE OR REPLACE FUNCTION blog.get_trending_posts(days_back INTEGER)
RETURNS TABLE(post_id INTEGER, score NUMERIC) AS $$
    SELECT
        p.id,
        -- views per day since publication, at least one day
        (p.view_count / GREATEST(EXTRACT(EPOCH FROM NOW() - p.published_at) / 86400, 1))::NUMERIC
    FROM blog.post p
    WHERE p.published_at > NOW() - make_interval(days => days_back)
    AND p.is_published
    ORDER BY 2 DESC;
$$ LANGUAGE sql STABLE;
```

```python
# Use the function from halfORM
trending = blog.execute_function('blog.get_trending_posts', 30)
for post_data in trending:
    print(f"Post {post_data['post_id']}: score {post_data['score']}")
```

The function ranks posts: its call belongs on the class of the posts, where
the model is at hand as `ho_model`, on the class and on its instances:

```python
class Post(blog.get_relation_class('blog.post')):
    def trending(self, days):
        return self.ho_model.execute_function('blog.get_trending_posts', days)

trending = Post().trending(30)
```

## Performance Principles

### Lazy Loading by Default

halfORM doesn't automatically load related data, giving you control over performance:

```python
# This doesn't load posts
author = Author(email='alice@example.com')

# This creates a new query for posts
posts = author.rfk_posts()

# This executes the posts query
post_count = posts.ho_count()
```

### Efficient Field Selection

Only select the fields you need:

```python
# ❌ Loads all columns (can be wasteful for large tables)
for author in Author():
    print(author['name'])

# ✅ Loads only needed columns
for author in Author().ho_select('first_name', 'last_name'):
    print(f"{author['first_name']} {author['last_name']}")
```

### Count vs Loading

Use count operations instead of loading data when you just need numbers:

```python
# ✅ Efficient - just counts
if Post(is_published=False).ho_count() > 0:
    print("Drafts exist")

# ❌ Inefficient - loads all draft posts
if len(list(Post(is_published=False))) > 0:
    print("Drafts exist")
```

!!! info "Counts for very large tables"
    Counts can be slow in PostgreSQL with very large tables

## Summary

These fundamentals form the foundation of all halfORM operations:

1. **Database-First**: Schema in SQL, code adapts
2. **SQL Transparency**: See and understand generated queries
3. **Declarative Queries**: Build intentions, execute when needed
4. **Object-as-Filter**: Instances represent data subsets
5. **Set Operations**: Relations behave like mathematical sets
6. **Explicit Schemas**: Always use `schema.table` format
7. **ho_ Prefix**: Clear method naming convention
8. **Lazy Evaluation**: Queries execute only when needed

Understanding these concepts will make all other halfORM features more intuitive and help you write more efficient, maintainable code.

!!! tip "Next Steps"
    Now that you understand the fundamentals, explore:
    
    - **[Good practices](good-practices.md)** - The habits from other ORMs to leave at the door
    - **[Relation API](api/relation.md)** - Filtering, set operations and query patterns
    - **[FKey API](api/fkey.md)** - Relationship navigation
    - **[Model API](api/model.md)** - Custom classes and business logic
# Kyykka.com

Repository for kyykka.com 2.0

## Setting up a local development environment

### Prerequisites

- Python 3.10 or newer
- MySQL
- Node.js (for frontend development)

### Backend Setup

1. Clone this repository:
   ```bash
   git clone https://github.com/Polytekninen-Willimiesklubi/kyykkacom.git
   cd kyykkacom
   ```

2. System dependencies:

- The project requires the native MySQL driver (`mysqlclient`). You must install the system build dependencies on Ubuntu/Debian:

   ```bash
   sudo apt update
   sudo apt install -y python3-dev default-libmysqlclient-dev pkg-config build-essential memcached
   ```

3. Create and activate a virtual environment:
   ```bash
   python -m venv .venv
   source .venv/bin/activate  # On Windows, use `.venv\Scripts\activate`
   ```

4. Install Python dependencies:
   ```bash
   # Install core dependencies
   pip install -e .

   # For development, install additional tools
   pip install -e .[dev]
   ```

5. Database setup:

- Create a MySQL database (example name `nkl` or the one you prefer).

- Create a local settings file at `nkl/settings_local.py` (this file is excluded from version control). Example `settings_local.py`:

   ```python
   SECRET_KEY = "replace-with-secure-key"
   DEBUG = True
   CSRF_TRUSTED_ORIGINS = ["http://localhost:3000", "http://localhost:5173"]
   DATABASES = {
       "default": {
           "ENGINE": "django.db.backends.mysql",
           "NAME": "nkl",
           "USER": "example",
           "PASSWORD": "example",
           "HOST": "127.0.0.1",
           "PORT": "3306",
       }
   }
   ```

- Run migrations:
   ```bash
   python manage.py migrate
   ```

- Populate a synthetic development dataset (optional):
   ```bash
   python manage.py seed_demo_data
   ```
   By default this creates:
   - 3 Seasons
   - 12 teams per season, with 6 players per team
   - Round-Robin and 8-team playoff bracket schedule for each season

   The command refuses to overwrite an existing season year, team name, or demo
   username. To customize the generated seasons:
   ```bash
   python manage.py seed_demo_data --seasons 2 --teams 8 --players-per-team 4 --start-year 2024
   ```

- Create a development superuser separately when needed:
   ```bash
   python manage.py create_demo_admin
   ```
   This creates `admin` / `admin` for the Django admin and site admin features.
   The weak password is only for isolated synthetic development data; never use it
   on a public or production database. The command refuses to change an existing
   `admin` account.

6. Start the development server:
   ```bash
   python manage.py runserver localhost:8000
   ```

### Frontend Setup


2. Navigate to the frontend directory:
   ```bash
   cd frontend
   ```

3. Install dependencies:
   ```bash
   npm install
   ```

4. Start the development server:
   ```bash
   npm run dev
   ```

The frontend will be available at `http://localhost:5173` by default.

## Development

For the best development experience, you can start both frontend and backend servers using the provided VS Code tasks:

```bash
# Start both backend and frontend servers
npm run dev
```

## Project Structure

- `/api/` - Django API application
- `/kyykka/` - Main Django application
- `/frontend/` - Vue.js frontend application
- `/nkl/` - Django project settings
- `/utils/` - Utility scripts and helpers


## Cache

Memcached is a separate service from the Python `pymemcache` client library. The
client is installed with the project's Python dependencies (`pip install -e .`);
the server must also be running at `127.0.0.1:11211` when Django runs directly on
your machine. The Django app uses it for cached season and statistics data.

- On Ubuntu/Debian, install and start the service:
  ```bash
  sudo apt install memcached
  sudo systemctl enable --now memcached
  systemctl status memcached
  ```
- On Windows, the recommended option is Docker Desktop. From the repository root,
  run:
  ```bash
  docker compose up -d memcached
  ```
  This publishes the service at `127.0.0.1:11211` for Django running on Windows.
  If Django is also running in the Compose `api` container, the Compose config
  automatically points it to `memcached:11211` instead.
- Alternatively, install Memcached inside Ubuntu on WSL2 using the Ubuntu
  instructions above (`sudo apt install memcached`, then
  `sudo service memcached start`). Run Django from that same WSL2 distribution
  so its `127.0.0.1:11211` connection reaches Memcached.

To check the connection, open the Django shell and make a short cache
round-trip:
```bash
python manage.py shell
```
```python
>>> from django.core.cache import cache
>>> cache.set("memcached-check", "ok", 30)
>>> cache.get("memcached-check")
'ok'
>>> cache.delete("memcached-check")
```
If this raises `ConnectionRefusedError`, start Memcached and verify it is
listening on port `11211`. For a non-default host or port, set
`MEMCACHED_LOCATION` (for example `192.168.1.20:11211`) before starting Django.
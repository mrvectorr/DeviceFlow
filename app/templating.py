from fastapi.templating import Jinja2Templates

from app.core.datetime_utils import format_dt, format_duration
from app.i18n import t

templates = Jinja2Templates(directory="app/templates")
templates.env.globals["t"] = t
templates.env.filters["format_dt"] = format_dt
templates.env.filters["format_duration"] = format_duration

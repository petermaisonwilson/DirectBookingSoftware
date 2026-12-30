"""Client-level presentation preferences, independent of financial rules."""
from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .app import esc, form_data, layout
from .font_preferences import FONT_STACKS, preference
from .setup015_core import audit, context_for, require_csrf, working_company
from .sql import execute_sql


def register_presentation_settings(app):
    database = app.state.database
    path = '/setup/presentation'

    @app.get(path, response_class=HTMLResponse)
    def presentation(request: Request, saved:int=0):
        context = context_for(database,request)
        def select(name):
            chosen = preference(context,name)
            return ''.join(f'<option value="{esc(font)}" {"selected" if font==chosen else ""}>{esc(font)}</option>' for font in FONT_STACKS)
        notice = '<p class="ok">Font preferences saved.</p>' if saved else ''
        return layout('Fonts and presentation',f'''<h1>Fonts and presentation</h1>
        <p><a href="/setup">Return to Setup</a></p>{notice}
        <form class="card" method="post" action="{path}">
        <input type="hidden" name="csrf" value="{esc(context['csrf_token'])}">
        <label for="system-font">System and printable document font</label>
        <select id="system-font" name="system_font">{select('system_font')}</select>
        <label for="email-font">Customer email font</label>
        <select id="email-font" name="email_font">{select('email_font')}</select>
        <p class="muted">These are independent settings for this client. Recipients without the chosen font see a compatible fallback.</p>
        <p><button>Save font preferences</button></p></form>''',context)

    @app.post(path)
    async def save(request: Request):
        context=context_for(database,request);cid=int(working_company(context))
        data=await form_data(request);require_csrf(context,data)
        after={name:data.get(name,'') for name in ('system_font','email_font')}
        if any(value not in FONT_STACKS for value in after.values()):
            raise HTTPException(400,'Choose an available font for both settings.')
        with database.reservation_write_transaction(cid) as c:
            row=execute_sql(c,'SELECT system_font,email_font FROM companies WHERE id=:tenant',(cid,)).fetchone()
            before=dict(row)
            if before!=after:
                execute_sql(c,'UPDATE companies SET system_font=:system,email_font=:email WHERE id=:tenant',
                            (after['system_font'],after['email_font'],cid))
                audit(database,context,cid,'COMPANY_FONT_PREFERENCES_UPDATED','company',cid,before=before,after=after,connection=c)
        return RedirectResponse(path+'?saved=1',303)

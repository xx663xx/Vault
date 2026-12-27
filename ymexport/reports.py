"""Standalone HTML reports for the daily music library."""
from __future__ import annotations

import html
from datetime import datetime
from pathlib import Path

from .paths import CATALOG_REPORT_NAME, MISSING_REPORT_NAME, configured_timezone


def render(state, problems=False, restore_ledger=None, scheduler_status=None, *, tz=None, tz_label=None):
    if tz is None or tz_label is None:
        cfg_tz, cfg_label = configured_timezone()
        tz = tz or cfg_tz
        tz_label = tz_label or cfg_label
    esc = lambda value: html.escape(str(value if value is not None else ''))
    def date(value, with_time=True):
        if not value:
            return '–'
        try:
            return datetime.fromisoformat(value).astimezone(tz).strftime('%d.%m.%Y %H:%M' if with_time else '%d.%m.%Y')
        except (ValueError, TypeError):
            return str(value)
    def members(values, dest_map=None):
        if not values and not dest_map:
            return '<span class="muted">–</span>'
        dest_labels = {
            'done': 'добавлен',
            'pending': 'в очереди',
            'skipped_unwritable': 'чужой плейлист',
            'playlist_deleted': 'плейлист удален',
            'failed': 'ошибка',
        }
        items_html = []
        if dest_map:
            for cid, dest in dest_map.items():
                st = dest.get('status', 'pending')
                label = dest_labels.get(st, st)
                if st == 'done' and dest.get('applied_position'):
                    label = f"добавлен, поз. {dest['applied_position']}"
                elif st == 'done' and dest.get('kind') == 'likes':
                    label = 'лайк поставлен'
                items_html.append(
                    '<li>' + esc(dest.get('title') or cid)
                    + ' <span class="dest-tag ' + esc(st) + '">' + esc(label) + '</span></li>'
                )
        else:
            for m in values.values():
                items_html.append(
                    '<li>' + esc(m['title']) + (' <span class="muted">*</span>' if m.get('unverified') else '') + '</li>'
                )
        return '<ul class="playlists">' + ''.join(items_html) + '</ul>'
    collection_order = {c['id']: i for i, c in enumerate(state['collections'])}
    def source_order(item):
        tid, record = item
        memberships = record['memberships']
        if 'likes' in memberships:
            return (0, min(memberships['likes']['positions']), tid)
        positions = [(collection_order.get(cid, len(collection_order)), min(m['positions']))
                     for cid, m in memberships.items() if m.get('positions')]
        return (1, min(positions, default=(len(collection_order), 0)), tid)

    restore_tracks = (restore_ledger or {}).get('tracks') or {}
    origin_labels = {
        'yandex_catalog': 'Яндекс Музыка (другой ID)',
        'local_library': 'Локальный файл',
        'manual_url': 'Ручная ссылка',
        'manual_file': 'Загружен вручную',
        'soundcloud': 'SoundCloud',
        'bandcamp': 'Bandcamp',
        'youtube': 'YouTube',
    }
    restore_status_labels = {
        'restored': ('restored', 'Восстановлен'),
        'partial': ('partial', 'Частично восстановлен'),
        'ready': ('queued', 'Готов (в очереди)'),
        'copy_ready': ('queued', 'Найден в Яндексе (в очереди)'),
        'availability_unconfirmed': ('unknown', 'Отложен (противоречие API)'),
        'available_again': ('present', 'Снова доступен'),
        'source_not_found': ('unavailable', 'В очереди (источник не найден)'),
        'network_error': ('queued', 'Временный сбой сети (повторится)'),
        'low_audio_quality': ('unavailable', 'В очереди (низкое качество звука)'),
        'missing_file': ('unavailable', 'В очереди (нет файла)'),
        'missing_cover': ('unavailable', 'В очереди (нет обложки)'),
        'preparation_failed': ('unavailable', 'Ошибка подготовки MP3'),
        'failed': ('unavailable', 'Ошибка восстановления'),
        'ignored': ('unknown', 'Пропущен вручную'),
        'pending': ('queued', 'В очереди'),
    }

    rows = []
    history_rows = []
    playlist_titles: dict[str, None] = {}
    uploads = 0
    unavailable = 0
    restored_count = 0
    queued_count = 0
    labels = {'present': 'Снова в медиатеке', 'unavailable': 'Недоступен',
              'absent': 'Нет в подборках', 'unknown': 'Нужна проверка'}
    for tid, record in sorted(state['tracks'].items(), key=source_order):
        if (problems and not record.get('platform_loss')) or (not problems and record['status'] != 'present'):
            continue
        meta = record['metadata']
        upload = bool(meta.get('is_upload') or meta.get('filename'))
        uploads += upload
        unavailable += record['status'] == 'unavailable'
        rest = restore_tracks.get(tid) if problems else None
        if rest:
            if rest.get('status') == 'restored':
                restored_count += 1
            elif record['status'] == 'unavailable' and rest.get('status') != 'ignored':
                queued_count += 1
        elif problems and record['status'] == 'unavailable':
            queued_count += 1
        title = meta.get('title') or meta.get('filename') or 'Название неизвестно'
        version = str(meta.get('version') or '').strip()
        if version and not title.casefold().endswith(f'({version.casefold()})'):
            title += ' (' + version + ')'
        artists = ', '.join(meta.get('artists', [])) or 'Не указан'
        positions = ', '.join(map(str, record['memberships'].get('likes', {}).get('positions', []))) or '–'
        info = [('Альбом', meta.get('album')), ('Имя файла', meta.get('filename')),
                ('Позиция в лайках', positions if positions != '–' else None), ('Исходный ID', tid)]
        if rest:
            aq = rest.get('audio_quality') or {}
            aq_summary = None
            if aq.get('quality_score') is not None:
                aq_summary = (
                    f"{aq['quality_score']}/100 · срез {aq.get('cutoff_hz', 0) / 1000:.1f} кГц"
                    f" · артефакты {aq.get('artifact_index', 0):.2f} · {aq.get('stereo_mode', '')}"
                )
                if aq.get('candidates_compared'):
                    aq_summary += f" (вариантов: {aq['candidates_compared']})"
            info.extend([
                ('ID копии', rest.get('copy_track_id')),
                ('Источник копии', origin_labels.get(rest.get('source_origin') or '', rest.get('source_origin'))),
                ('Обновление копии',
                 f"Заменен на оригинал Яндекса (была UGC {rest['upgraded_from_ugc_id']})"
                 if rest.get('upgraded_from_ugc_id') else None),
                ('Качество звука', aq_summary),
                ('Воспроизведение', 'подтверждено' if rest.get('playback_verified') else None),
                ('Причина/ошибка', rest.get('last_error')),
            ])
        description = '<dl>' + ''.join('<dt>' + esc(k) + '</dt><dd>' + esc(v) + '</dd>' for k, v in info if v) + '</dl>'
        if problems:
            events = []
            for event in state['events']:
                if event['track_id'] != tid:
                    continue
                events.append('<li><time>' + esc(date(event['at'])) + '</time> ' + esc(labels.get(event['to'], event['to'])) + '</li>')
            if events:
                description += '<ul class="history">' + ''.join(events) + '</ul>'
        copy_btn = '<button type="button" class="copy-id" data-copy-id="' + esc(tid) + '">ID ' + esc(tid) + ' · копировать</button>'
        details = '<details class="track-details"><summary>Детали</summary>' + description + copy_btn + '</details>'
        row_members = record['historical_memberships'] if problems else record['memberships']
        row_pl_titles = [str(m.get('title') or '').strip() for m in (row_members or {}).values() if m.get('title')]
        if problems and rest and rest.get('destinations'):
            for d in rest['destinations'].values():
                t_name = str(d.get('title') or '').strip()
                if t_name and t_name not in row_pl_titles:
                    row_pl_titles.append(t_name)
        for t_name in row_pl_titles:
            playlist_titles[t_name] = None
        search_blob = ' '.join([title, artists, str(meta.get('album') or ''), str(tid), *row_pl_titles]).lower()
        pl_attr = '|' + '|'.join(t.replace('|', ' ') for t in row_pl_titles) + '|'
        if problems:
            status = record['status']
            if rest and status == 'unavailable' and rest.get('status') in restore_status_labels:
                badge_cls, badge_text = restore_status_labels[rest['status']]
            else:
                badge_cls, badge_text = status, labels.get(status, status)
            dest_map = rest.get('destinations') if rest and status == 'unavailable' else None
            reason_html = ''
            if rest and rest.get('status') not in ('restored', 'available_again'):
                reason_text = rest.get('last_error') or ''
                if not reason_text and rest.get('status') == 'availability_unconfirmed':
                    reason_text = 'Противоречивый ответ API Яндекса; восстановление отложено.'
                if reason_text:
                    reason_html = '<div class="reason">' + esc(reason_text) + '</div>'
            is_finished = (status == 'present') or bool(rest and rest.get('status') in ('restored', 'ignored'))
            id_copy_inline = '' if is_finished else ('<div>' + copy_btn + '</div>')
            cells = ['<td>' + esc(title) + '</td>', '<td>' + esc(artists) + '</td>',
                     '<td>' + members(record['historical_memberships'], dest_map) + '</td>',
                     '<td><span class="status ' + esc(badge_cls) + '">' + esc(badge_text) + '</span>' + reason_html + id_copy_inline + '</td>',
                     '<td class="date">' + esc(date(record.get('first_platform_loss'))) + '</td>', '<td>' + details + '</td>']
            row_html = (
                '<tr data-track-row="1" data-search="' + esc(search_blob)
                + '" data-playlists="' + esc(pl_attr) + '">'
                + ''.join(cells) + '</tr>'
            )
            if is_finished:
                history_rows.append(row_html)
            else:
                rows.append(row_html)
        else:
            source = '<span class="source upload">Личная загрузка</span>' if upload else '<span class="source">Яндекс</span>'
            cells = ['<td class="position">' + esc(positions) + '</td>', '<td>' + esc(title) + '</td>',
                     '<td>' + esc(artists) + '</td>', '<td>' + members(record['memberships']) + '</td>',
                     '<td>' + source + '</td>', '<td>' + details + '</td>']
            row_html = (
                '<tr data-track-row="1" data-search="' + esc(search_blob)
                + '" data-playlists="' + esc(pl_attr)
                + '" data-source="' + ('upload' if upload else 'yandex') + '">'
                + ''.join(cells) + '</tr>'
            )
            rows.append(row_html)

    title = 'Пропавшие треки' if problems else 'Каталог'
    headers = ['Трек', 'Исполнитель', 'Где был и куда добавлен', 'Статус', 'Обнаружен', ''] if problems else ['№', 'Трек', 'Исполнитель', 'Плейлисты', 'Источник', '']
    def number(value):
        return f'{value:,}'.replace(',', ' ')
    total_problem_rows = len(rows) + len(history_rows)
    if problems:
        stats = (
            '<span>В очереди <strong>' + number(queued_count) + '</strong></span>'
            + '<span>Восстановлено <strong>' + number(restored_count) + '</strong></span>'
            + '<span>Сейчас недоступны <strong>' + number(unavailable) + '</strong></span>'
            + '<span>В истории <strong>' + number(total_problem_rows) + '</strong></span>'
        )
    else:
        stats = '<span>Треков <strong>' + number(len(rows)) + '</strong></span><span>Личных загрузок <strong>' + number(uploads) + '</strong></span>'
    nav = '<nav aria-label="Разделы">' + ''.join(
        '<a href="' + href + '"' + (' aria-current="page"' if active else '') + '>' + label + '</a>'
        for href, label, active in [(CATALOG_REPORT_NAME, 'Каталог', not problems), (MISSING_REPORT_NAME, 'Пропавшие', problems)]) + '</nav>'
    empty_msg = 'Активная очередь пуста – все пропавшие треки восстановлены или вернулись' if (problems and history_rows) else 'Пропавших треков пока нет'
    body = ''.join(rows) or f'<tr><td colspan="6" class="empty">{empty_msg}</td></tr>'
    thead = '<thead><tr>' + ''.join('<th scope="col">' + (esc(h) if h else '<span class="sr-only">Подробности</span>') + '</th>' for h in headers) + '</tr></thead>'
    alert_html = ''
    if problems and isinstance(scheduler_status, dict):
        alert_msg = scheduler_status.get('last_error_alert') or ''
        if not alert_msg and scheduler_status.get('exit_code') == 41:
            alert_msg = 'Токен Яндекс Музыки истек – требуется повторный вход.'
        elif not alert_msg and int(scheduler_status.get('consecutive_failures') or 0) >= 2:
            alert_msg = f"Несколько подряд неудачных запусков по расписанию ({scheduler_status.get('consecutive_failures')}). Проверь scheduled-run.log."
        if alert_msg:
            alert_html = '<div class="alert" role="alert">' + esc(alert_msg) + '</div>'
    archive_html = ''
    if problems and history_rows:
        archive_html = (
            '<details class="archive-section"><summary>Восстановленные и история ('
            + number(len(history_rows))
            + ')</summary><div class="table-wrap"><table class="problems">'
            + thead + '<tbody>' + ''.join(history_rows) + '</tbody></table></div></details>'
        )
    sorted_playlists = sorted(playlist_titles.keys(), key=lambda name: (name != 'Мне нравится', name.casefold()))
    pl_options = '<option value="">Все плейлисты</option>' + ''.join(
        '<option value="' + esc(name.replace('|', ' ')) + '">' + esc(name) + '</option>'
        for name in sorted_playlists
    )
    source_filter_html = ''
    if not problems:
        source_filter_html = (
            '<select id="filter-source" aria-label="Фильтр по источнику">'
            '<option value="">Все источники</option>'
            '<option value="yandex">Яндекс</option>'
            '<option value="upload">Личные загрузки</option>'
            '</select>'
        )
    toolbar_html = (
        '<section class="toolbar" aria-label="Поиск и фильтры">'
        '<input type="search" id="filter-search" placeholder="Поиск по треку, исполнителю, плейлисту или ID..." autocomplete="off">'
        '<select id="filter-playlist" aria-label="Фильтр по плейлисту">' + pl_options + '</select>'
        + source_filter_html
        + '<span id="filter-count" class="filter-count" aria-live="polite"></span>'
        '</section>'
    )
    script_html = (
        '<script>(function(){'
        'var q=document.getElementById("filter-search");'
        'var pl=document.getElementById("filter-playlist");'
        'var src=document.getElementById("filter-source");'
        'var cnt=document.getElementById("filter-count");'
        'var rows=Array.prototype.slice.call(document.querySelectorAll("tr[data-track-row]"));'
        'var arch=document.querySelector(".archive-section");'
        'function apply(){'
        'var term=(q?q.value:"").trim().toLowerCase();'
        'var pval=pl?pl.value:"";'
        'var sval=src?src.value:"";'
        'var active=Boolean(term||pval||sval);'
        'var shown=0,archShown=0;'
        'for(var i=0;i<rows.length;i++){'
        'var r=rows[i];'
        'var ok=(!term||(r.getAttribute("data-search")||"").indexOf(term)!==-1)'
        '&&(!pval||(r.getAttribute("data-playlists")||"").indexOf("|"+pval+"|")!==-1)'
        '&&(!sval||r.getAttribute("data-source")===sval);'
        'r.classList.toggle("is-hidden",!ok);'
        'if(ok){shown++;if(arch&&arch.contains(r))archShown++;}'
        '}'
        'if(arch&&active&&archShown>0)arch.open=true;'
        'if(cnt)cnt.textContent=active?("Показано: "+shown+" из "+rows.length):"";'
        '}'
        'if(q)q.addEventListener("input",apply);'
        'if(pl)pl.addEventListener("change",apply);'
        'if(src)src.addEventListener("change",apply);'
        'document.addEventListener("click",function(e){'
        'var btn=e.target.closest?e.target.closest(".copy-id"):null;'
        'if(!btn)return;'
        'var val=btn.getAttribute("data-copy-id")||"";'
        'function mark(){var orig=btn.textContent;btn.textContent="Скопировано";btn.classList.add("copied");'
        'setTimeout(function(){btn.textContent=orig;btn.classList.remove("copied");},1400);}'
        'if(navigator.clipboard&&navigator.clipboard.writeText){navigator.clipboard.writeText(val).then(mark,fallback);}else{fallback();}'
        'function fallback(){var ta=document.createElement("textarea");ta.value=val;ta.style.position="fixed";ta.style.opacity="0";'
        'document.body.appendChild(ta);ta.select();try{document.execCommand("copy");mark();}catch(_){}document.body.removeChild(ta);}'
        '});'
        '})();</script>'
    )
    css = Path(__file__).with_name('report_style.css').read_text(encoding='utf-8')
    return ('<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
            '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'; script-src \'unsafe-inline\'; base-uri \'none\'">'
            '<title>' + title + ' · Яндекс Музыка</title><style>' + css + '</style></head><body>'
            '<main><header><span class="brand">Моя музыка</span>' + nav + '</header><section class="heading">'
            '<div><h1>' + title + '</h1><div class="counts">' + stats + '</div></div>'
            '<p class="updated">Обновлено <time>' + esc(date(state['updated_at'])) + '</time><span>' + esc(tz_label) + '</span></p></section>'
            + alert_html
            + toolbar_html
            + '<div class="table-wrap"><table class="' + ('problems' if problems else 'catalog') + '">'
            + thead + '<tbody>' + body + '</tbody></table></div>' + archive_html + '</main>' + script_html + '</body></html>')

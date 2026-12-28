"""Fetch only the public Saguenay timetable at build time, never a user's route."""
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import requests

URL = 'https://saguenay.tmix.se/Tmix.Cap.TdExport.WebApi/gtfs/'
MAX_SIZE = 8 * 1024 * 1024


def download():
    with requests.get(URL, stream=True, timeout=(5, 12), allow_redirects=False) as response:
        response.raise_for_status()
        data = BytesIO()
        for chunk in response.iter_content(65536):
            data.write(chunk)
            if data.tell() > MAX_SIZE:
                raise ValueError('GTFS export too large')
    with ZipFile(data) as archive:
        if sum(item.file_size for item in archive.infolist()) > 64 * 1024 * 1024:
            raise ValueError('GTFS expanded size too large')
        for name in ('stops', 'routes', 'trips', 'stop_times', 'calendar_dates'):
            if not archive.getinfo(name + '.txt').file_size:
                raise ValueError('GTFS data missing')
        if archive.testzip():
            raise ValueError('Invalid GTFS archive')
    return data.getvalue()


if __name__ == '__main__':
    try:
        content = download()
        Path(__file__).with_name('sts.gtfs.zip').write_bytes(content)
        print('STS timetable ready', len(content))
    except Exception as exc:
        # A transport outage must not take the chat or reminders offline.
        print('STS timetable unavailable', type(exc).__name__)

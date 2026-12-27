# SPDX-FileCopyrightText: 2023 TOYOTA MOTOR CORPORATION and MaaS Blender Contributors
# SPDX-License-Identifier: Apache-2.0
import io
import unittest
import zipfile
from datetime import date

from gtfs import GtfsFilesReader

FILES = {
    "agency.txt": (
        "agency_id,agency_name,agency_url,agency_timezone\n"
        "A1,Agency,https://example.com,Asia/Tokyo\n"
    ),
    "stops.txt": (
        "stop_id,stop_name,stop_lat,stop_lon\n"
        "S1,Stop1,36.6,137.2\nS2,Stop2,36.7,137.3\n"
    ),
    "routes.txt": "route_id,route_long_name,route_short_name,route_type\nR1,Route,R,3\n",
    "calendar.txt": (
        "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,"
        "start_date,end_date\nWEEKDAY,1,1,1,1,1,0,0,20220101,20221231\n"
    ),
    "calendar_dates.txt": "service_id,date,exception_type\nHOLIDAY,20220103,1\n",
    "stop_times.txt": (
        "trip_id,stop_id,arrival_time,departure_time\n"
        "T1,S1,9:00:00,9:00:00\nT1,S2,9:10:00,9:10:00\n"
    ),
    "trips.txt": "trip_id,route_id,service_id,block_id\nT1,R1,HOLIDAY,\n",
}


class GtfsFilesReaderTestCase(unittest.TestCase):
    def test_service_defined_only_in_calendar_dates(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            for name, content in FILES.items():
                archive.writestr(name, content)

        with zipfile.ZipFile(buffer) as archive:
            service = GtfsFilesReader(archive).trips["T1"].service

        self.assertTrue(service.is_operation(date(2022, 1, 3)))
        self.assertFalse(service.is_operation(date(2022, 1, 4)))


if __name__ == "__main__":
    unittest.main()

# SPDX-FileCopyrightText: 2023 TOYOTA MOTOR CORPORATION and MaaS Blender Contributors
# SPDX-License-Identifier: Apache-2.0
import io
import unittest
import zipfile
from datetime import date

import gtfs.reader
import gtfs_flex.reader

COMMON_FILES = {
    "stops.txt": (
        "stop_id,stop_name,stop_lat,stop_lon\n"
        "S1,Stop1,36.6,137.2\nS2,Stop2,36.7,137.3\n"
    ),
    "calendar.txt": (
        "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,"
        "start_date,end_date\nWEEKDAY,1,1,1,1,1,0,0,20220101,20221231\n"
    ),
    "calendar_dates.txt": "service_id,date,exception_type\nHOLIDAY,20220103,1\n",
    "trips.txt": "trip_id,service_id\nT1,HOLIDAY\n",
}


def create_archive(files: dict[str, str]):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in (COMMON_FILES | files).items():
            archive.writestr(name, content)
    return zipfile.ZipFile(buffer)


class CalendarDatesOnlyServiceTestCase(unittest.TestCase):
    """service_id may be defined in calendar_dates.txt, but not in calendar.txt"""

    def assert_operates_only_on_added_date(self, service):
        self.assertTrue(service.is_operation(date(2022, 1, 3)))
        self.assertFalse(service.is_operation(date(2022, 1, 4)))

    def test_gtfs(self):
        archive = create_archive(
            {
                "stop_times.txt": (
                    "trip_id,stop_id,arrival_time,departure_time\n"
                    "T1,S1,9:00:00,9:00:00\nT1,S2,9:10:00,9:10:00\n"
                )
            }
        )
        reader = gtfs.reader.FilesReader(archive)
        self.assert_operates_only_on_added_date(reader.trips["T1"].service)

    def test_gtfs_flex(self):
        archive = create_archive(
            {
                "location_groups.txt": (
                    "location_group_id,location_group_name\nG1,Group1\n"
                ),
                "location_group_stops.txt": "location_group_id,stop_id\nG1,S1\n",
                "stop_times.txt": (
                    "trip_id,location_group_id,"
                    "start_pickup_drop_off_window,end_pickup_drop_off_window\n"
                    "T1,G1,9:00:00,17:00:00\n"
                ),
            }
        )
        reader = gtfs_flex.reader.FilesReader(archive)
        self.assert_operates_only_on_added_date(reader.trips["T1"].service)


if __name__ == "__main__":
    unittest.main()

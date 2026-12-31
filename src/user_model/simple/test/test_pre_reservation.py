# SPDX-License-Identifier: Apache-2.0
import unittest
from unittest.mock import AsyncMock

import controller
from core import Location, Route, Trip
from jschema import response
from jschema.query import PreferenceMode
from mblib.jschema import events
from user_manager import UserManager


def location(name):
    return Location(name, 35.0, 139.0)


def leg(org, dst, dept, arrv, service):
    return Trip(location(org), location(dst), dept, arrv, service)


def payload(name):
    return {"locationId": name, "lat": 35.0, "lng": 139.0}


class PreReservationTest(unittest.IsolatedAsyncioTestCase):
    async def start_route(
        self, second="routedeviation", *, single=False, alternate=None
    ):
        route = [
            leg("home", "p1", 60, 65, "walking"),
            leg("p1", "p2", 70, 80, "ondemand"),
        ]
        if single:
            route += [leg("p2", "end", 80, 85, "walking")]
        else:
            route += [
                leg("p2", "p3", 80, 85, "walking"),
                leg("p3", "p4", 90, 100, second),
                leg("p4", "end", 100, 105, "walking"),
            ]
        manager = UserManager(PreferenceMode.fixed, ["ondemand", "routedeviation"])
        manager.route_planner = AsyncMock()
        manager.route_planner.plan.return_value = [Route(route)]
        if alternate is not None:
            manager.route_planner.plan.return_value.append(Route(alternate))
        controller.manager = manager
        self.addCleanup(setattr, controller, "manager", None)
        self.manager = manager
        await controller.triggered(
            events.DemandEvent.model_validate(
                {
                    "eventType": "DEMAND",
                    "time": 0,
                    "details": {
                        "userId": "user",
                        "demandId": "demand",
                        "dept": 60,
                        "org": payload("home"),
                        "dst": payload("end"),
                    },
                }
            )
        )
        if second == "ondemand":
            self.assertEqual(self.drain_through(59), [])
            return None
        return await self.pop_at(0, "RESERVE", "ondemand")

    async def pop_at(self, time, kind, service):
        found = []
        while self.manager.peek() <= time:
            result = response.Step.model_validate(controller.step())
            found.extend(result.events)
        self.assertEqual(
            [(e.time, e.eventType, e.service) for e in found],
            [(time, kind, service)],
        )
        return found[0]

    def drain_through(self, time):
        found = []
        while self.manager.peek() <= time:
            found.extend(response.Step.model_validate(controller.step()).events)
        return found

    async def confirm(self, request, org, dst, dept, arrv, *, success=True, time=0):
        await controller.triggered(
            events.ReservedEvent.model_validate(
                {
                    "eventType": "RESERVED",
                    "time": time,
                    "source": request.service,
                    "details": {
                        "userId": request.details.userId,
                        "demandId": request.details.demandId,
                        "success": success,
                        "route": [
                            {
                                "org": payload(org),
                                "dst": payload(dst),
                                "dept": dept,
                                "arrv": arrv,
                            }
                        ]
                        if success
                        else [],
                    },
                }
            )
        )

    async def motion(self, kind, request, at, stop):
        model = events.DepartedEvent if kind == "DEPARTED" else events.ArrivedEvent
        await controller.triggered(
            model.model_validate(
                {
                    "eventType": kind,
                    "time": at,
                    "source": request.service,
                    "details": {
                        "userId": request.details.userId,
                        "demandId": request.details.demandId,
                        "location": payload(stop),
                    },
                }
            )
        )

    async def walk(self, start, end, org, dst):
        walk = await self.pop_at(start, "RESERVE", "walking")
        self.assertEqual(walk.details.org.locationId, org)
        self.assertEqual(walk.details.dst.locationId, dst)
        await self.confirm(walk, org, dst, start, end, time=start)
        depart = await self.pop_at(start, "DEPART", "walking")
        await self.motion("DEPARTED", depart, start, org)
        await self.motion("ARRIVED", depart, end, dst)

    async def test_single_reserved_leg(self):
        first = await self.start_route(single=True)
        await self.confirm(first, "p1", "p2", 72, 81)
        self.assertEqual(self.drain_through(59), [])
        await self.walk(60, 65, "home", "p1")
        depart = await self.pop_at(65, "DEPART", "ondemand")
        self.assertEqual(depart.details.demandId, first.details.demandId)
        await self.motion("DEPARTED", depart, 72, "p1")
        await self.motion("ARRIVED", depart, 81, "p2")
        await self.walk(81, 86, "p2", "end")
        self.assertEqual(self.drain_through(100), [])

    async def test_two_reserved_legs_with_updated_stops_and_times(self):
        first = await self.start_route()
        await self.confirm(first, "updated1", "updated2", 72, 82)
        second = await self.pop_at(0, "RESERVE", "routedeviation")
        await self.confirm(second, "updated3", "p4", 92, 102)
        self.assertEqual(self.drain_through(59), [])
        await self.walk(60, 67, "home", "updated1")
        depart = await self.pop_at(67, "DEPART", "ondemand")
        await self.motion("DEPARTED", depart, 72, "updated1")
        await self.motion("ARRIVED", depart, 82, "updated2")
        await self.walk(82, 87, "updated2", "updated3")
        depart = await self.pop_at(87, "DEPART", "routedeviation")
        self.assertEqual(depart.details.demandId, second.details.demandId)
        await self.motion("DEPARTED", depart, 92, "updated3")
        await self.motion("ARRIVED", depart, 102, "p4")
        await self.walk(102, 107, "p4", "end")

    async def test_repeated_service_reserves_each_leg_at_pickup(self):
        await self.start_route(second="ondemand")
        await self.walk(60, 65, "home", "p1")
        first = await self.pop_at(65, "RESERVE", "ondemand")
        await self.confirm(first, "p1", "p2", 70, 80, time=65)
        depart = await self.pop_at(65, "DEPART", "ondemand")
        await self.motion("DEPARTED", depart, 70, "p1")
        await self.motion("ARRIVED", depart, 80, "p2")
        await self.walk(80, 85, "p2", "p3")
        second = await self.pop_at(85, "RESERVE", "ondemand")
        self.assertEqual(second.details.org.locationId, "p3")
        self.assertEqual(second.details.demandId, first.details.demandId)

    async def test_second_service_rejection_uses_the_trip_origin(self):
        first = await self.start_route()
        await self.confirm(first, "p1", "p2", 70, 80)
        second = await self.pop_at(0, "RESERVE", "routedeviation")
        await self.confirm(second, "p3", "p4", 90, 100, success=False)
        self.assertEqual(self.drain_through(59), [])
        await self.walk(60, 120, "home", "end")

    async def test_fallback_skips_service_that_may_still_hold_a_reservation(self):
        alternate = [leg("home", "end", 60, 105, "ondemand")]
        first = await self.start_route(alternate=alternate)
        await self.confirm(first, "p1", "p2", 70, 80)
        second = await self.pop_at(0, "RESERVE", "routedeviation")
        await self.confirm(second, "p3", "p4", 90, 100, success=False)
        await self.walk(60, 120, "home", "end")

    async def test_unanswered_reservation_times_out_and_late_answer_is_ignored(self):
        first = await self.start_route()
        await self.confirm(first, "p1", "p2", 70, 80)
        second = await self.pop_at(0, "RESERVE", "routedeviation")
        self.assertEqual(self.drain_through(5), [])
        self.assertEqual(self.drain_through(6), [])
        await self.confirm(second, "p3", "p4", 90, 100, time=7)
        self.assertEqual(self.drain_through(59), [])
        await self.walk(60, 120, "home", "end")

    async def test_connection_failure_falls_back_before_travel(self):
        first = await self.start_route()
        await self.confirm(first, "p1", "p2", 70, 89)
        second = await self.pop_at(0, "RESERVE", "routedeviation")
        await self.confirm(second, "p3", "p4", 90, 100)
        self.assertEqual(self.drain_through(59), [])
        await self.walk(60, 120, "home", "end")

    async def test_late_passenger_walks_from_actual_pickup(self):
        first = await self.start_route(single=True)
        await self.confirm(first, "p1", "p2", 70, 80)
        await self.walk(60, 71, "home", "p1")
        found = self.drain_through(71)
        self.assertEqual(
            [(e.eventType, e.service) for e in found],
            [("RESERVE", "walking")],
        )
        self.assertEqual(found[-1].details.org.locationId, "p1")

    async def test_boarding_timeout_clears_waiters_and_starts_fallback(self):
        first = await self.start_route(single=True)
        await self.confirm(first, "p1", "p2", 70, 80)
        await self.walk(60, 65, "home", "p1")
        await self.pop_at(65, "DEPART", "ondemand")
        self.assertEqual(self.drain_through(75), [])
        event_types = [e.eventType for e in self.drain_through(76)]
        self.assertEqual(event_types, ["RESERVE"])
        self.assertEqual(
            [key.source for key in self.manager._event_manager._events], ["walking"]
        )

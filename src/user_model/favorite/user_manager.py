# SPDX-FileCopyrightText: 2023 TOYOTA MOTOR CORPORATION and MaaS Blender Contributors
# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import dataclasses
import itertools
import logging
from dataclasses import replace
from math import isclose

from core import Location, Route, Runner, Task, User
from event import (
    ArrivedEvent,
    DepartedEvent,
    DepartEvent,
    EventIdentifier,
    ReservedEvent,
    ReserveEvent,
)
from event import (
    Manager as EventManager,
)
from jschema.query import SortType, UserType

from planner import Planner

logger = logging.getLogger(__name__)


class Trip(Task):
    def __init__(
        self,
        manager: EventManager,
        org: Location,
        dst: Location,
        service: str,
        dept: float,
        arrv: float | None = None,
        fail: list[Task] | None = None,
    ):
        self.event_manager = manager
        self.service = service
        self.org = org
        self.dst = dst
        self.dept = dept
        self.arrv = arrv
        self.fail = fail or []

    def __call__(self, user: User):
        return self.event_manager.env.process(self._process(user))

    def _process(self, user: User):
        dept = self.event_manager.env.now
        # modify expected arrival if the departure is changed
        arrv = dept + (self.arrv - self.dept) if self.arrv else None
        self.event_manager.enqueue(
            ReserveEvent(
                service=self.service,
                user_id=user.user_id,
                demand_id=user.demand_id,
                org=self.org,
                dst=self.dst,
                dept=dept,
                arrv=arrv,
                now=dept,
            )
        )
        event: ReservedEvent = yield self.event_manager.event(
            ReservedEvent(source=self.service, user_id=user.user_id)
        )
        if not event.success:
            if not self.fail:
                logger.warning(
                    f"Ignore the user's, {event.user_id}, events "
                    f"because the {event.source} service could not be reserved and the fail-process was not configured."
                )
            return self.fail

        self.event_manager.enqueue(
            DepartEvent(
                service=self.service,
                user_id=user.user_id,
                demand_id=user.demand_id,
                now=self.event_manager.env.now,
            )
        )
        # not yield, only wait arrived event here.
        self.event_manager.event(
            DepartedEvent(
                source=self.service,
                user_id=user.user_id,
                demand_id=user.demand_id,
                location=self.org,
            )
        )

        yield self.event_manager.event(
            ArrivedEvent(
                source=self.service,
                user_id=user.user_id,
                demand_id=user.demand_id,
                location=self.dst,
            )
        )


@dataclasses.dataclass(frozen=True)
class RouteFilter:
    def __call__(self, plans: list[Route]) -> list[Route]:
        plans = [plan for plan in self._sorted(plans) if self._check(plan)]
        assert plans, "no user_favorite_plans"
        return plans

    def _sorted(self, plans: list[Route]):
        return plans

    def _check(self, plan: Route) -> bool:
        # everything pass
        return True


@dataclasses.dataclass(frozen=True)
class SortTypeRouteFilter(RouteFilter):
    sort_type: SortType | None

    @staticmethod
    def _debug_route(plans: list[Route]):
        logger.debug(f"arrvs {[p.arrv for p in plans]}")
        logger.debug(f"walking_time {[p.walking_time for p in plans]}")

    def _sorted(self, plans: list[Route]):
        self._debug_route(plans)
        if self.sort_type is None:
            return plans
        match self.sort_type:
            case SortType.BY_ARRIVAL_TIME:
                sorted_plans = sorted(plans, key=lambda x: x.arrv)
            case SortType.BY_WALKING_TIME:
                sorted_plans = sorted(plans, key=lambda x: x.walking_time)
            case _:
                raise ValueError(f"Invalid sort type {self.sort_type}")
        self._debug_route(sorted_plans)
        return sorted_plans


@dataclasses.dataclass(frozen=True)
class FavoriteRouteFilter(RouteFilter):
    favorite_service: set[str] | None
    walking_time_limit_min: float

    def _check(self, plan: Route) -> bool:
        if plan.is_walking_only():  # only walking routes remain
            return True
        return self._check_service(plan) and self._check_walking_limit(plan)

    def _check_service(self, plan: Route) -> bool:
        if self.favorite_service is None:
            return True
        if self.favorite_service == {"walking"}:
            return False
        services = {t.service for t in plan.trips}
        return bool(self.favorite_service & services)

    def _check_walking_limit(self, plan: Route) -> bool:
        walking_time = sum(
            t.arrv - t.dept for t in plan.trips if t.service == "walking"
        )
        return walking_time <= self.walking_time_limit_min


@dataclasses.dataclass(frozen=True)
class FavoriteSortedRouteFilter(SortTypeRouteFilter, FavoriteRouteFilter):
    pass


class Wait(Task):
    """
    waiting for departure
    """

    def __init__(self, manager: EventManager, dept: float):
        self.event_manager = manager
        self.dept = dept

    def __call__(self, user: User):
        return self.event_manager.env.process(self._process(user))

    def _process(self, _: User):
        if self.dept > self.event_manager.env.now:
            yield self.event_manager.env.timeout(self.dept - self.event_manager.env.now)


RESERVATION_RESPONSE_TIMEOUT = 5.0  # simulation minutes
BOARDING_TIMEOUT = 5.0  # after the confirmed pickup time


def same_location(first: Location, second: Location) -> bool:
    return (
        first.location_id == second.location_id
        and isclose(first.lat, second.lat, rel_tol=0, abs_tol=1e-6)
        and isclose(first.lng, second.lng, rel_tol=0, abs_tol=1e-6)
    )


class Reserve(Task):
    """Reserve the selected legs, then run the itinerary in travel order."""

    def __init__(
        self,
        manager: EventManager,
        route: Route,
        indices: list[int],
    ):
        self.event_manager = manager
        self.route = route
        self.indices = indices
        self.service = route.trips[indices[0]].service
        self.org = route.org
        self.dst = route.dst
        self.fail: list[Task] = []

    def __call__(self, user: User):
        return self.event_manager.env.process(self._process(user))

    def _fallback(self, user, departure):
        if self.fail and not isinstance(self.fail[0], Reserve):
            yield Wait(self.event_manager, departure)(user)
        return self.fail

    def _process(self, user: User):
        manager = self.event_manager
        env = manager.env
        departure = max(self.route.dept, user.dept)
        trips = list(self.route.trips)
        changed_walks = set()

        def is_connected():
            """Apply the confirmed times and check that the legs still connect."""
            at = max(env.now, departure)
            location = self.org
            for index, trip in enumerate(trips):
                if not same_location(location, trip.org):
                    return False
                if index in self.indices:
                    if at > trip.dept or trip.arrv < trip.dept:
                        return False
                    at = trip.arrv
                else:
                    if trip.service != "walking":
                        at = max(at, trip.dept)
                    at += trip.arrv - trip.dept
                location = trip.dst
            return same_location(location, self.dst)

        def apply_offer(index, route):
            offers = [trip for trip in route if trip.service == trips[index].service]
            if len(offers) != 1:
                return False
            offer = offers[0]
            original = trips[index]
            trips[index] = offer
            access = sum(
                walk.arrv - walk.dept
                for walk in route
                if walk.service == "walking"
                and walk.org.location_id == original.org.location_id
                and walk.dst.location_id == offer.org.location_id
            )
            egress = sum(
                walk.arrv - walk.dept
                for walk in route
                if walk.service == "walking"
                and walk.org.location_id == offer.dst.location_id
                and walk.dst.location_id == original.dst.location_id
            )
            # Use the mobility endpoints for the surrounding walking legs.
            # Walking calculates its duration again if its endpoints change.
            for neighbor, endpoint, stop, extra in (
                (index - 1, "dst", offer.org, access),
                (index + 1, "org", offer.dst, egress),
            ):
                if 0 <= neighbor < len(trips) and trips[neighbor].service == "walking":
                    walk = trips[neighbor]
                    if not same_location(getattr(walk, endpoint), stop):
                        changed_walks.add(neighbor)
                    trips[neighbor] = replace(
                        walk, arrv=walk.arrv + extra, **{endpoint: stop}
                    )
            return True

        for index in self.indices:
            trip = trips[index]
            manager.enqueue(
                ReserveEvent(
                    service=trip.service,
                    user_id=user.user_id,
                    demand_id=user.demand_id,
                    org=trip.org,
                    dst=trip.dst,
                    dept=trip.dept,
                    arrv=trip.arrv,
                    now=env.now,
                )
            )
            identifier = ReservedEvent(source=trip.service, user_id=user.user_id)
            event = yield from manager.wait_through(
                identifier, env.now + RESERVATION_RESPONSE_TIMEOUT
            )
            if (
                event is None
                or not event.success
                or not event.route
                or not apply_offer(index, event.route)
            ):
                return (yield from self._fallback(user, departure))

        if not is_connected():
            return (yield from self._fallback(user, departure))

        yield Wait(manager, departure)(user)
        location = self.org
        for index, trip in enumerate(trips):
            if index not in self.indices:
                if trip.service != "walking":
                    yield Wait(manager, trip.dept)(user)
                result = yield Trip(
                    manager,
                    trip.org,
                    trip.dst,
                    trip.service,
                    trip.dept,
                    None if index in changed_walks else trip.arrv,
                )(user)
                if result is not None:
                    break
                location = trip.dst
                continue

            if env.now > trip.dept:
                break
            identity = {
                "source": trip.service,
                "user_id": user.user_id,
                "demand_id": user.demand_id,
            }
            arrived = ArrivedEvent(location=trip.dst, **identity)
            arrival = manager.event(arrived)
            manager.enqueue(
                DepartEvent(trip.service, user.user_id, user.demand_id, env.now)
            )
            boarded = yield from manager.wait_through(
                DepartedEvent(location=trip.org, **identity),
                trip.dept + BOARDING_TIMEOUT,
            )
            if boarded is None:
                manager.discard(arrived)
                break
            event = yield arrival
            location = event.location
            if not same_location(location, trip.dst):
                break
        else:
            return

        # Recovery starts at the actual location when travel is already under way.
        if not same_location(location, self.dst):
            return [Trip(manager, location, self.dst, "walking", env.now)]
        return []


def filter_plans_by_fixed_service(
    plans: list[Route], fixed_service: str
) -> list[Route]:
    if fixed_service == "walking":  # select walk-only route
        return [plan for plan in plans if plan.is_walking_only()]
    else:  # select route containing the service
        result = [
            plan
            for plan in plans
            if fixed_service in {trip.service for trip in plan.trips}
        ]
        if result:
            return result
        else:
            logger.warning(
                f"The designated transportation service '{fixed_service}' cannot be used to trip "
                f"from the origin '{plans[0].org}' to the destination '{plans[0].dst}'."
                f"This is independent of the reservation conditions."
            )
            logger.warning(
                f"ignore fixed service, because of no plan using {fixed_service=}"
            )
            return plans


class UserManager(Runner):
    _event_manager: EventManager
    _route_filter: dict[str, RouteFilter]  # key: userId
    route_planner: Planner | None
    confirmed_services: list[str]

    def __init__(
        self,
        user_params: dict[str, UserType | None],
        confirmed_services: list[str] | None = None,
    ):
        super().__init__()
        self._event_manager = EventManager(env=self.env)
        self._route_filter = {
            k: FavoriteSortedRouteFilter(
                favorite_service=v.favorite_service,
                walking_time_limit_min=v.walking_time_limit_min,
                sort_type=v.sort_type,
            )
            if v
            else RouteFilter()
            for k, v in user_params.items()
        }
        self.route_planner = None
        self.confirmed_services = confirmed_services or []

    async def close(self):
        if self.route_planner:
            await self.route_planner.close()

    @property
    def triggered_events(self):
        events = self._event_manager.dequeue()
        return events

    def setup_planner(self, endpoint: str):
        self.route_planner = Planner(endpoint=endpoint)

    async def demand(
        self,
        user_id: str,
        demand_id: str,
        org: Location,
        dst: Location,
        dept: float | None,
        arrv: float | None,
        fixed_service: str | None,
    ):
        """Add the mobility demand of the user.

        Select a route where fixed_service is used.
        If fixed_service is not specified, select the first result of the route search.
        """
        dept = dept if dept else self.env.now

        route_plans = await self.route_planner.plan(org, dst, dept, arrv)

        import pprint

        logger.debug(f"plans_from_otp_planner num={len(route_plans)}")
        for rp in route_plans:
            logger.debug(pprint.pformat(rp))

        assert user_id in self._route_filter, f"{user_id=} not includes on users"
        route_filter = self._route_filter[user_id]
        tasks = self.plans_to_trips(route_plans, fixed_service, route_filter)
        user = User(
            user_id=user_id,
            demand_id=demand_id,
            org=org,
            dst=dst,
            dept=dept,
            tasks=self.wait_for_departure(dept, tasks),  # add waiting task
        )
        self.env.process(user.run())

    def trigger(self, event: EventIdentifier):
        self._event_manager.trigger(event)

    def wait_for_departure(self, dept: float, tasks: list[Task]):
        """
        add task of waiting for departure
        """
        task = tasks[0]
        if isinstance(task, Trip) and self.env.now < dept:
            return [Wait(self._event_manager, dept=dept), *tasks]
        else:
            return tasks

    def plans_to_trips(
        self, plans: list[Route], fixed_service: str | None, route_filter: RouteFilter
    ):
        if fixed_service:  # check for each DEMAND event
            plans = filter_plans_by_fixed_service(plans, fixed_service)
        else:  # check for each user
            plans = route_filter(plans)

        # ToDo: Unclear criteria for determining walking plan
        # No alternative plan
        if len(plans) == 1:
            return self.trips_with_walking_in_case_of_failure(
                self._plan_to_trips(plans[0])
            )

        # ToDo: Consider whether the planner is responsible for returning the walking route.
        return self.trips_with_subsequent_in_case_of_failure(
            self._plan_to_trips(plans[0]),
            self._plan_to_trips(plans[1]),
        )

    def trips_with_walking_in_case_of_failure(self, trips: list[Reserve] | list[Trip]):
        for trip in trips:
            if len(trip.fail) == 0:
                if isinstance(trip, Reserve):
                    trip.fail = [
                        Trip(
                            self._event_manager,
                            org=trip.org,
                            dst=trip.dst,
                            dept=trip.route.dept,
                            service="walking",
                        )
                    ]
                else:
                    assert isinstance(trip, Trip)
                    # never fail to reservation walking
                    if trip.service != "walking":
                        trip.fail = [
                            Trip(
                                self._event_manager,
                                org=trip.org,
                                dst=trips[-1].dst,
                                dept=trip.dept,
                                service="walking",
                            )
                        ]
        return trips

    def trips_with_subsequent_in_case_of_failure(
        self,
        primary_trips: list[Reserve] | list[Trip],
        secondary_trips: list[Reserve] | list[Trip],
    ):
        # If the primary plan is on foot
        if all(trip.service == "walking" for trip in primary_trips):
            return primary_trips

        if isinstance(primary_trips[0], Reserve):
            primary = primary_trips[0]
            reserved_services = {
                primary.route.trips[index].service for index in primary.indices
            }
            secondary_services = {
                leg.service
                for task in secondary_trips
                for leg in (task.route.trips if isinstance(task, Reserve) else [task])
            }
            # An earlier reservation can still be held by the service.
            if reserved_services.isdisjoint(secondary_services):
                primary.fail = self.trips_with_walking_in_case_of_failure(
                    secondary_trips
                )
                return primary_trips
            return self.trips_with_walking_in_case_of_failure(primary_trips)

        # If the secondary plan is on foot
        if all(trip.service == "walking" for trip in secondary_trips):
            return self.trips_with_walking_in_case_of_failure(primary_trips)

        # If the secondary plan is confirmed service
        if isinstance(secondary_trips[0], Reserve):
            return self.trips_with_walking_in_case_of_failure(primary_trips)

        # Set up second plan, as recovery plan for the (first) mobility trip
        # ToDo: secondary trips on might not always be suitable.
        assert isinstance(secondary_trips[0], Trip)
        mobility_trip = next(
            itertools.dropwhile(lambda e: e.service == "walking", primary_trips)
        )
        recovery_trips = list(
            itertools.dropwhile(lambda e: e.service == "walking", secondary_trips)
        )
        mobility_trip.fail = [
            Trip(
                self._event_manager,
                org=mobility_trip.org,
                dst=recovery_trips[0].org,
                dept=recovery_trips[0].dept,
                service="walking",
            ),
            *self.trips_with_walking_in_case_of_failure(recovery_trips),
        ]
        return self.trips_with_walking_in_case_of_failure(primary_trips)

    def _plan_to_trips(self, route: Route):
        services = [trip.service for trip in route]
        # Reserve one leg per service. Repeated services keep their usual
        # reserve-at-pickup flow because the service stores one booking per user.
        indices = [
            index
            for index, service in enumerate(services)
            if service != "walking"
            and service in self.confirmed_services
            and services.count(service) == 1
        ]
        if indices:
            return [Reserve(self._event_manager, route, indices)]
        else:
            return [
                Trip(
                    self._event_manager,
                    org=trip.org,
                    dst=trip.dst,
                    dept=trip.dept,
                    service=trip.service,
                )
                for trip in route
            ]

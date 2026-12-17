//! The display's real-time clock, schedules, holidays, weekend and
//! daylight savings (`nec_pd_sdk.py`: `command_date_and_time_*`,
//! `command_*schedule*`, `command_holiday_*`, `command_weekend_*`,
//! `command_daylight_savings_*` and their helpers).
//!
//! Every method fails with the crate's [`Error`]: a transport or protocol
//! fault, [`Error::InvalidArgument`] for a value the command cannot carry,
//! or [`Error::CommandStatus`] where the display reports a failed write.

use crate::client::Monitor;
use crate::protocol::{Error, Payload, Reader, Result, unexpected};
use crate::transport::Transport;

/// The display's clock (`PDDateTimeTuple`). `year` is 0-99 (from 2000).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub struct DateTime {
    pub status: u8,
    pub year: u8,
    pub month: u8,
    pub day: u8,
    /// 0-6; ignored on write (the display works it out).
    pub weekday: u8,
    pub hour: u8,
    pub minute: u8,
    /// 0 = off, 1 = on.
    pub daylight_savings: u8,
}

/// A full calendar date and time, the stand-in for the SDK helpers'
/// Python `datetime`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct CalendarDateTime {
    pub year: u16,
    pub month: u8,
    pub day: u8,
    pub hour: u8,
    pub minute: u8,
}

/// A basic schedule program (`PDScheduleTuple`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub struct Schedule {
    pub status: u8,
    pub program_no: u8,
    pub turn_on_hour: u8,
    pub turn_on_minute: u8,
    pub turn_off_hour: u8,
    pub turn_off_minute: u8,
    pub timer_input: u8,
    pub week_setting: u8,
    pub option: u8,
    pub picture_mode: u8,
    pub extension_1: u8,
    pub extension_2: u8,
    pub extension_3: u8,
    pub extension_4: u8,
    pub extension_5: u8,
    pub extension_6: u8,
    pub extension_7: u8,
}

/// Reply to enabling or disabling a schedule
/// (`PDScheduleEnableDisableTuple`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ScheduleEnableDisable {
    pub status: u8,
    pub program_no: u8,
    pub enable_disable: u8,
}

/// An advanced schedule program (`PDAdvancedScheduleTuple`). `year` is
/// the full year (2000 + n), or 0 when unset.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub struct AdvancedSchedule {
    pub status: u8,
    pub program_no: u8,
    /// [`schedule::ON_EVENT`] or [`schedule::OFF_EVENT`].
    pub event: u8,
    pub hour: u8,
    pub minute: u8,
    pub input: u8,
    /// Day bits, see [`schedule::MONDAY`] and friends.
    pub week: u8,
    /// Type bits, see [`schedule::EVERY_DAY`] and friends.
    pub kind: u8,
    pub picture_mode: u8,
    pub year: u16,
    pub month: u8,
    pub day: u8,
    pub order: u8,
    pub extension_1: u8,
    pub extension_2: u8,
    pub extension_3: u8,
}

/// A holiday (`PDHolidayTuple`). `year` is the full year or 0.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub struct Holiday {
    pub status: u8,
    pub id: u8,
    /// Bit 0: date range, bit 1: single date, bit 2: day of a week.
    pub kind: u8,
    pub year: u16,
    pub month: u8,
    pub day: u8,
    pub week_of_month: u8,
    pub day_of_week: u8,
    pub end_month: u8,
    pub end_day: u8,
}

/// The weekend days (`PDWeekendTuple`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Weekend {
    pub status: u8,
    pub weekend: u8,
}

/// Daylight savings rules (`PDDaylightSavingsTuple`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub struct DaylightSavings {
    pub status: u8,
    pub begin_month: u8,
    /// Week of the month, 1-5.
    pub begin_day1: u8,
    /// Day of the week, 1-7.
    pub begin_day2: u8,
    pub begin_time_hour: u8,
    pub begin_time_minute: u8,
    pub end_month: u8,
    pub end_day1: u8,
    pub end_day2: u8,
    pub end_time_hour: u8,
    pub end_time_minute: u8,
    /// 0-3.
    pub time_difference: u8,
}

/// Schedule constants (the SDK's `PDSchedule` class).
pub mod schedule {
    pub const ON_EVENT: u8 = 1;
    pub const OFF_EVENT: u8 = 2;

    pub const EVERY_DAY: u8 = 0x01;
    pub const SPECIFIC_DAYS: u8 = 0x02;
    pub const ENABLED: u8 = 0x04;
    pub const WEEKDAYS: u8 = 0x08;
    pub const WEEKENDS: u8 = 0x10;
    pub const HOLIDAYS: u8 = 0x20;
    pub const ONE_DAY: u8 = 0x40;

    pub const MONDAY: u8 = 0x01;
    pub const TUESDAY: u8 = 0x02;
    pub const WEDNESDAY: u8 = 0x04;
    pub const THURSDAY: u8 = 0x08;
    pub const FRIDAY: u8 = 0x10;
    pub const SATURDAY: u8 = 0x20;
    pub const SUNDAY: u8 = 0x40;
}

fn check(ok: bool, what: &str) -> Result<()> {
    if ok {
        Ok(())
    } else {
        Err(Error::InvalidArgument(what.to_string()))
    }
}

fn expect_len(r: &Reader<'_>, len: usize) -> Result<()> {
    if r.remaining() == len {
        Ok(())
    } else {
        Err(unexpected(format!(
            "reply length {} (expected {len})",
            r.remaining()
        )))
    }
}

fn status_ok(status: u8) -> Result<()> {
    if status == 0 {
        Ok(())
    } else {
        Err(Error::CommandStatus(status))
    }
}

/// Years above 2000 are sent as an offset from 2000, as the SDK does.
fn short_year(year: u16) -> Result<u8> {
    let year = if year > 2000 { year - 2000 } else { year };
    u8::try_from(year).map_err(|_| Error::InvalidArgument(format!("year {year}")))
}

fn full_year(year: u8) -> u16 {
    if year > 0 { u16::from(year) + 2000 } else { 0 }
}

/// `get_schedule_from_message`: `write` selects the write reply, which
/// carries a status byte.
fn parse_schedule(r: &mut Reader<'_>, write: bool) -> Result<Schedule> {
    expect_len(r, if write { 38 } else { 36 })?;
    r.expect(&Payload::new().word(if write { 0xC322 } else { 0xC321 }))?;
    // The SDK reads the write status but then reports 0; it is kept here.
    let status = if write { r.byte()? } else { 0 };
    Ok(Schedule {
        status,
        program_no: r.byte()?,
        turn_on_hour: r.byte()?,
        turn_on_minute: r.byte()?,
        turn_off_hour: r.byte()?,
        turn_off_minute: r.byte()?,
        timer_input: r.byte()?,
        week_setting: r.byte()?,
        option: r.byte()?,
        picture_mode: r.byte()?,
        extension_1: r.byte()?,
        extension_2: r.byte()?,
        extension_3: r.byte()?,
        extension_4: r.byte()?,
        extension_5: r.byte()?,
        extension_6: r.byte()?,
        extension_7: r.byte()?,
    })
}

/// `get_advanced_schedule_from_message`.
fn parse_advanced_schedule(r: &mut Reader<'_>, write: bool) -> Result<AdvancedSchedule> {
    expect_len(r, if write { 36 } else { 34 })?;
    r.expect(&Payload::new().word(if write { 0xC33E } else { 0xC33D }))?;
    let status = if write { r.byte()? } else { 0 };
    let program_no = r.byte()?;
    let event = r.byte()?;
    if !(1..=2).contains(&event) {
        return Err(unexpected(format!(
            "schedule event {event} (expected 1 or 2)"
        )));
    }
    Ok(AdvancedSchedule {
        status,
        program_no,
        event,
        hour: r.byte()?,
        minute: r.byte()?,
        input: r.byte()?,
        week: r.byte()?,
        kind: r.byte()?,
        picture_mode: r.byte()?,
        year: full_year(r.byte()?),
        month: r.byte()?,
        day: r.byte()?,
        order: r.byte()?,
        extension_1: r.byte()?,
        extension_2: r.byte()?,
        extension_3: r.byte()?,
    })
}

/// `get_holiday_from_message`. `write` is the SDK's `command` (0 = read,
/// 1 = write).
fn parse_holiday(r: &mut Reader<'_>, program_no: u8, write: bool) -> Result<Holiday> {
    expect_len(r, if write { 26 } else { 24 })?;
    // The SDK joins these two checks with `and`, so a wrong prefix alone
    // slips through; both are required here.
    r.expect(&Payload::new().word(0xCB19))?;
    r.expect(&Payload::new().byte(u8::from(write)))?;
    let status = if write { r.byte()? } else { 0 };
    let id = r.byte()?;
    if id != program_no {
        return Err(unexpected(format!("holiday {id}, expected {program_no}")));
    }
    let kind = r.byte()?;
    let mut holiday = Holiday {
        status,
        id,
        kind,
        year: full_year(r.byte()?),
        month: r.byte()?,
        ..Holiday::default()
    };
    if kind & 0x02 != 0 {
        holiday.day = r.byte()?;
        if kind & 0x01 != 0 {
            // The reference document's layout is off here; the SDK skips
            // two unused fields before the end date.
            r.raw(4)?;
            holiday.end_month = r.byte()?;
            holiday.end_day = r.byte()?;
        }
    } else if kind & 0x04 != 0 {
        // Likewise, one unused field before the week of the month.
        r.raw(2)?;
        holiday.week_of_month = r.byte()?;
        holiday.day_of_week = r.byte()?;
    }
    Ok(holiday)
}

impl<T: Transport> Monitor<T> {
    /// `command_date_and_time_read`.
    pub fn date_and_time_read(&mut self) -> Result<DateTime> {
        let payload = Payload::new().word(0xC211);
        self.command(&payload, |r| {
            expect_len(r, 18)?;
            r.expect(&Payload::new().word(0xC311))?;
            Ok(DateTime {
                status: 0,
                year: r.byte()?,
                month: r.byte()?,
                day: r.byte()?,
                weekday: r.byte()?,
                hour: r.byte()?,
                minute: r.byte()?,
                daylight_savings: r.byte()?,
            })
        })
    }

    /// `command_date_and_time_write`. `value.year` is 0-99.
    pub fn date_and_time_write(&mut self, value: &DateTime) -> Result<DateTime> {
        check(value.year <= 99, "year must be 0-99")?;
        check((1..=12).contains(&value.month), "month must be 1-12")?;
        check((1..=31).contains(&value.day), "day must be 1-31")?;
        check(value.weekday <= 6, "weekday must be 0-6")?;
        check(value.hour <= 23, "hour must be 0-23")?;
        check(value.minute <= 59, "minute must be 0-59")?;
        check(
            value.daylight_savings <= 1,
            "daylight_savings must be 0 or 1",
        )?;
        let payload = Payload::new()
            .word(0xC212)
            .byte(value.year)
            .byte(value.month)
            .byte(value.day)
            .byte(value.weekday)
            .byte(value.hour)
            .byte(value.minute)
            .byte(value.daylight_savings);
        self.command(&payload, |r| {
            expect_len(r, 20)?;
            r.expect(&Payload::new().word(0xC312))?;
            let status = r.byte()?;
            status_ok(status)?;
            Ok(DateTime {
                status,
                year: r.byte()?,
                month: r.byte()?,
                day: r.byte()?,
                weekday: r.byte()?,
                hour: r.byte()?,
                minute: r.byte()?,
                daylight_savings: r.byte()?,
            })
        })
    }

    /// `helper_date_and_time_write`: set the clock from a calendar date
    /// (year 2000-2099).
    pub fn date_and_time_write_calendar(
        &mut self,
        value: &CalendarDateTime,
        daylight_savings: u8,
    ) -> Result<DateTime> {
        let year = value
            .year
            .checked_sub(2000)
            .and_then(|y| u8::try_from(y).ok())
            .ok_or_else(|| Error::InvalidArgument(format!("year {}", value.year)))?;
        self.date_and_time_write(&DateTime {
            status: 0,
            year,
            month: value.month,
            day: value.day,
            weekday: 0,
            hour: value.hour,
            minute: value.minute,
            daylight_savings,
        })
    }

    /// `helper_date_and_time_write_keep_daylight_savings_setting`.
    pub fn date_and_time_write_keep_daylight_savings_setting(
        &mut self,
        value: &CalendarDateTime,
    ) -> Result<DateTime> {
        let current = self.date_and_time_read()?;
        self.date_and_time_write_calendar(value, current.daylight_savings)
    }

    /// `helper_date_and_time_read`: the clock as a calendar date, and the
    /// daylight savings flag.
    pub fn date_and_time_read_calendar(&mut self) -> Result<(CalendarDateTime, u8)> {
        let value = self.date_and_time_read()?;
        Ok((
            CalendarDateTime {
                year: u16::from(value.year) + 2000,
                month: value.month,
                day: value.day,
                hour: value.hour,
                minute: value.minute,
            },
            value.daylight_savings,
        ))
    }

    /// `command_advanced_schedule_read`: `program_no` is 0-based (0-30).
    pub fn advanced_schedule_read(&mut self, program_no: u8) -> Result<AdvancedSchedule> {
        check(program_no <= 30, "program_no must be 0-30")?;
        let payload = Payload::new().word(0xC23D).byte(program_no);
        self.command(&payload, |r| parse_advanced_schedule(r, false))
    }

    /// `command_advanced_schedule_write`: `program_no` is 0-based (0-30).
    pub fn advanced_schedule_write(
        &mut self,
        program_no: u8,
        schedule: &AdvancedSchedule,
    ) -> Result<AdvancedSchedule> {
        check(program_no <= 30, "program_no must be 0-30")?;
        check((1..=2).contains(&schedule.event), "event must be 1 or 2")?;
        check(schedule.hour <= 24, "hour must be 0-24")?;
        check(schedule.minute <= 60, "minute must be 0-60")?;
        check(schedule.week <= 0x7F, "week must be 0-0x7F")?;
        let payload = Payload::new()
            .word(0xC23E)
            .byte(program_no)
            .byte(schedule.event)
            .byte(schedule.hour)
            .byte(schedule.minute)
            .byte(schedule.input)
            .byte(schedule.week)
            .byte(schedule.kind)
            .byte(schedule.picture_mode)
            .byte(short_year(schedule.year)?)
            .byte(schedule.month)
            .byte(schedule.day)
            .byte(schedule.order)
            .byte(schedule.extension_1)
            .byte(schedule.extension_2)
            .byte(schedule.extension_3);
        self.command(&payload, |r| parse_advanced_schedule(r, true))
    }

    /// `command_advanced_schedule_enable_disable`: `enable` 1, disable 0.
    pub fn advanced_schedule_enable_disable(
        &mut self,
        program_no: u8,
        enable_disable: u8,
    ) -> Result<ScheduleEnableDisable> {
        check(program_no <= 30, "program_no must be 0-30")?;
        self.schedule_enable_disable_with(0xC23F, 0xC33F, program_no, enable_disable)
    }

    fn schedule_enable_disable_with(
        &mut self,
        command: u16,
        reply: u16,
        program_no: u8,
        enable_disable: u8,
    ) -> Result<ScheduleEnableDisable> {
        let payload = Payload::new()
            .word(command)
            .byte(program_no)
            .byte(enable_disable);
        self.command(&payload, |r| {
            expect_len(r, 10)?;
            r.expect(&Payload::new().word(reply))?;
            Ok(ScheduleEnableDisable {
                status: r.byte()?,
                program_no: r.byte()?,
                enable_disable: r.byte()?,
            })
        })
    }

    /// `command_schedule_read`: `program_no` is 0-based (the SDK accepts
    /// 0-7).
    pub fn schedule_read(&mut self, program_no: u8) -> Result<Schedule> {
        check(program_no <= 7, "program_no must be 0-7")?;
        let payload = Payload::new().word(0xC221).byte(program_no);
        self.command(&payload, |r| parse_schedule(r, false))
    }

    /// `command_schedule_write`: `program_no` is 0-based (0-7).
    pub fn schedule_write(&mut self, program_no: u8, schedule: &Schedule) -> Result<Schedule> {
        check(program_no <= 7, "program_no must be 0-7")?;
        check(schedule.turn_on_hour <= 24, "turn_on_hour must be 0-24")?;
        check(schedule.turn_off_hour <= 24, "turn_off_hour must be 0-24")?;
        check(schedule.turn_on_minute <= 60, "turn_on_minute must be 0-60")?;
        check(
            schedule.turn_off_minute <= 60,
            "turn_off_minute must be 0-60",
        )?;
        check(schedule.week_setting <= 0x7F, "week_setting must be 0-0x7F")?;
        let payload = Payload::new()
            .word(0xC222)
            .byte(program_no)
            .byte(schedule.turn_on_hour)
            .byte(schedule.turn_on_minute)
            .byte(schedule.turn_off_hour)
            .byte(schedule.turn_off_minute)
            .byte(schedule.timer_input)
            .byte(schedule.week_setting)
            .byte(schedule.option)
            .byte(schedule.picture_mode)
            .byte(schedule.extension_1)
            .byte(schedule.extension_2)
            .byte(schedule.extension_3)
            .byte(schedule.extension_4)
            .byte(schedule.extension_5)
            .byte(schedule.extension_6)
            .byte(schedule.extension_7);
        self.command(&payload, |r| parse_schedule(r, true))
    }

    /// `command_schedule_enable_disable`.
    pub fn schedule_enable_disable(
        &mut self,
        program_no: u8,
        enable_disable: u8,
    ) -> Result<ScheduleEnableDisable> {
        check(program_no <= 30, "program_no must be 0-30")?;
        self.schedule_enable_disable_with(0xC215, 0xC315, program_no, enable_disable)
    }

    /// `command_holiday_read`: holiday 0-50.
    pub fn holiday_read(&mut self, program_no: u8) -> Result<Holiday> {
        check(program_no <= 50, "program_no must be 0-50")?;
        let payload = Payload::new().word(0xCA19).byte(0).byte(program_no);
        self.command(&payload, |r| parse_holiday(r, program_no, false))
    }

    /// `command_holiday_write`: holiday 0-50. Which fields are sent
    /// depends on `holiday.kind`.
    pub fn holiday_write(&mut self, program_no: u8, holiday: &Holiday) -> Result<Holiday> {
        check(program_no <= 50, "program_no must be 0-50")?;
        let mut payload = Payload::new()
            .word(0xCA19)
            .byte(0x01)
            .byte(program_no)
            .byte(holiday.kind)
            .byte(short_year(holiday.year)?)
            .byte(holiday.month);
        if holiday.kind & 0x02 != 0 {
            payload = payload.byte(holiday.day);
        }
        if holiday.kind & 0x04 != 0 {
            payload = payload
                .byte(0)
                .byte(holiday.week_of_month)
                .byte(holiday.day_of_week);
        }
        if holiday.kind & 0x01 != 0 {
            payload = payload
                .byte(0)
                .byte(0)
                .byte(holiday.end_month)
                .byte(holiday.end_day);
        }
        self.command(&payload, |r| parse_holiday(r, program_no, true))
    }

    /// `command_weekend_read`.
    pub fn weekend_read(&mut self) -> Result<Weekend> {
        let payload = Payload::new().word(0xCA1A).byte(0x00);
        self.command(&payload, |r| {
            expect_len(r, 8)?;
            r.expect(&Payload::new().word(0xCB1A))?;
            r.expect(&Payload::new().byte(0x00))?;
            Ok(Weekend {
                status: 0,
                weekend: r.byte()?,
            })
        })
    }

    /// `command_weekend_write`.
    pub fn weekend_write(&mut self, weekend: u8) -> Result<Weekend> {
        let payload = Payload::new().word(0xCA1A).byte(0x01).byte(weekend);
        self.command(&payload, |r| {
            expect_len(r, 10)?;
            r.expect(&Payload::new().word(0xCB1A))?;
            r.expect(&Payload::new().byte(0x01))?;
            Ok(Weekend {
                status: r.byte()?,
                weekend: r.byte()?,
            })
        })
    }

    /// `command_daylight_savings_read`.
    pub fn daylight_savings_read(&mut self) -> Result<DaylightSavings> {
        let payload = Payload::new().word(0xCA01).byte(0x00);
        self.command(&payload, |r| {
            expect_len(r, 30)?;
            r.expect(&Payload::new().word(0xCB01))?;
            r.expect(&Payload::new().byte(0x00))?;
            Ok(DaylightSavings {
                status: r.byte()?,
                begin_month: r.byte()?,
                begin_day1: r.byte()?,
                begin_day2: r.byte()?,
                begin_time_hour: r.byte()?,
                begin_time_minute: r.byte()?,
                end_month: r.byte()?,
                end_day1: r.byte()?,
                end_day2: r.byte()?,
                end_time_hour: r.byte()?,
                end_time_minute: r.byte()?,
                time_difference: r.byte()?,
            })
        })
    }

    /// `command_daylight_savings_write`.
    pub fn daylight_savings_write(&mut self, value: &DaylightSavings) -> Result<()> {
        check(
            (1..=12).contains(&value.begin_month),
            "begin_month must be 1-12",
        )?;
        check(
            (1..=5).contains(&value.begin_day1),
            "begin_day1 must be 1-5",
        )?;
        check(
            (1..=7).contains(&value.begin_day2),
            "begin_day2 must be 1-7",
        )?;
        check(value.begin_time_hour <= 23, "begin_time_hour must be 0-23")?;
        check(
            value.begin_time_minute <= 59,
            "begin_time_minute must be 0-59",
        )?;
        check(
            (1..=12).contains(&value.end_month),
            "end_month must be 1-12",
        )?;
        check((1..=5).contains(&value.end_day1), "end_day1 must be 1-5")?;
        check((1..=7).contains(&value.end_day2), "end_day2 must be 1-7")?;
        check(value.end_time_hour <= 23, "end_time_hour must be 0-23")?;
        check(value.end_time_minute <= 59, "end_time_minute must be 0-59")?;
        check(value.time_difference <= 3, "time_difference must be 0-3")?;
        let payload = Payload::new()
            .word(0xCA01)
            .byte(0x01)
            .byte(value.begin_month)
            .byte(value.begin_day1)
            .byte(value.begin_day2)
            .byte(value.begin_time_hour)
            .byte(value.begin_time_minute)
            .byte(value.end_month)
            .byte(value.end_day1)
            .byte(value.end_day2)
            .byte(value.end_time_hour)
            .byte(value.end_time_minute)
            .byte(value.time_difference);
        self.command(&payload, |r| {
            expect_len(r, 8)?;
            r.expect(&Payload::new().word(0xCB01))?;
            r.expect(&Payload::new().byte(0x01))?;
            status_ok(r.byte()?)
        })
    }

    /// `command_daylight_savings_on_off_read`: 0 = off, 1 = on.
    pub fn daylight_savings_on_off_read(&mut self) -> Result<u8> {
        let payload = Payload::new().word(0xCA01).byte(0x02);
        self.command(&payload, |r| {
            expect_len(r, 10)?;
            r.expect(&Payload::new().word(0xCB01))?;
            r.expect(&Payload::new().byte(0x02))?;
            status_ok(r.byte()?)?;
            r.byte()
        })
    }

    /// `command_daylight_savings_on_off_write`: 0 = off, 1 = on.
    pub fn daylight_savings_on_off_write(&mut self, value: u8) -> Result<()> {
        check(value <= 1, "value must be 0 or 1")?;
        let payload = Payload::new().word(0xCA01).byte(0x03).byte(value);
        self.command(&payload, |r| {
            expect_len(r, 8)?;
            r.expect(&Payload::new().word(0xCB01))?;
            r.expect(&Payload::new().byte(0x03))?;
            status_ok(r.byte()?)
        })
    }

    /// `helper_read_schedules`: every basic schedule program.
    pub fn read_schedules(&mut self) -> Result<Vec<Schedule>> {
        // The SDK loops over range(1, 7) and so misses program 0, the
        // first of its documented 0-based programs 0-6.
        (0..=6).map(|n| self.schedule_read(n)).collect()
    }

    /// `helper_read_advanced_schedules`: programs 1-29, as the SDK reads.
    pub fn read_advanced_schedules(&mut self) -> Result<Vec<AdvancedSchedule>> {
        (1..30).map(|n| self.advanced_schedule_read(n)).collect()
    }

    /// `helper_read_holidays`: holidays 1-49, as the SDK reads.
    pub fn read_holidays(&mut self) -> Result<Vec<Holiday>> {
        (1..50).map(|n| self.holiday_read(n)).collect()
    }
}

impl AdvancedSchedule {
    /// `helper_advanced_schedule_is_empty`.
    #[must_use]
    pub fn is_empty(&self) -> bool {
        self.hour == 24 && self.minute == 60
    }

    /// `helper_advanced_schedule_is_enabled`.
    #[must_use]
    pub fn is_enabled(&self) -> bool {
        self.kind & schedule::ENABLED != 0
    }

    /// `helper_advanced_schedule_is_every_day`.
    #[must_use]
    pub fn is_every_day(&self) -> bool {
        self.kind & schedule::EVERY_DAY != 0
    }

    /// `helper_advanced_schedule_is_every`.
    #[must_use]
    pub fn is_every(&self) -> bool {
        self.kind & schedule::SPECIFIC_DAYS != 0 && self.week != 0
    }

    /// `helper_advanced_schedule_is_specific_days`.
    #[must_use]
    pub fn is_specific_days(&self) -> bool {
        self.kind & schedule::SPECIFIC_DAYS != 0 && self.week == 0
    }

    /// `helper_advanced_schedule_is_weekdays`.
    #[must_use]
    pub fn is_weekdays(&self) -> bool {
        self.kind & schedule::WEEKDAYS != 0
    }

    /// `helper_advanced_schedule_is_weekends`.
    #[must_use]
    pub fn is_weekends(&self) -> bool {
        self.kind & schedule::WEEKENDS != 0
    }

    /// `helper_advanced_schedule_is_holidays`.
    #[must_use]
    pub fn is_holidays(&self) -> bool {
        self.kind & schedule::HOLIDAYS != 0
    }

    /// `helper_advanced_schedule_is_one_day`.
    #[must_use]
    pub fn is_one_day(&self) -> bool {
        self.kind & schedule::ONE_DAY != 0
    }

    /// `helper_advanced_schedule_type_string`.
    #[must_use]
    pub fn type_string(&self) -> &'static str {
        if self.kind & schedule::EVERY_DAY != 0 {
            "Every Day"
        } else if self.kind & schedule::SPECIFIC_DAYS != 0 {
            if self.week != 0 {
                "Every "
            } else {
                "Specific Days"
            }
        } else if self.kind & schedule::WEEKDAYS != 0 {
            "Weekdays"
        } else if self.kind & schedule::WEEKENDS != 0 {
            "Weekends"
        } else if self.kind & schedule::HOLIDAYS != 0 {
            "Holidays"
        } else if self.kind & schedule::ONE_DAY != 0 {
            "One Day on "
        } else {
            ""
        }
    }
}

/// `helper_advanced_schedule_week_string`: e.g. `"Mon, Tues, Fri"`.
#[must_use]
pub fn advanced_schedule_week_string(week: u8) -> String {
    // The SDK writes `str != ", "` before Friday, so it never adds that
    // separator; it is added here.
    const DAYS: [(u8, &str); 7] = [
        (schedule::MONDAY, "Mon"),
        (schedule::TUESDAY, "Tues"),
        (schedule::WEDNESDAY, "Wed"),
        (schedule::THURSDAY, "Thurs"),
        (schedule::FRIDAY, "Fri"),
        (schedule::SATURDAY, "Sat"),
        (schedule::SUNDAY, "Sun"),
    ];
    DAYS.iter()
        .filter(|(bit, _)| week & bit != 0)
        .map(|(_, name)| *name)
        .collect::<Vec<_>>()
        .join(", ")
}

/// `helper_advanced_schedule_set_type`: `kind`, plus the enabled bit.
#[must_use]
pub fn advanced_schedule_set_type(kind: u8, enable: bool) -> u8 {
    if enable {
        kind | schedule::ENABLED
    } else {
        kind
    }
}

/// `helper_advanced_schedule_set_week`: combine day bits.
#[must_use]
pub fn advanced_schedule_set_week(days: &[u8]) -> u8 {
    // The SDK adds the values, so a repeated day corrupts the mask;
    // OR-ing them does not.
    days.iter().fold(0, |acc, d| acc | d)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::testing::{Fake, monitor};

    #[test]
    fn reads_the_clock() {
        let mut m = monitor(Fake::new().command(b"C211", b"C31118061103090F01"));
        let t = m.date_and_time_read().unwrap();
        assert_eq!(
            (
                t.year,
                t.month,
                t.day,
                t.weekday,
                t.hour,
                t.minute,
                t.daylight_savings
            ),
            (0x18, 6, 0x11, 3, 9, 15, 1)
        );
        let mut m = monitor(Fake::new().command(b"C211", b"C31118061103090F01"));
        let (cal, dst) = m.date_and_time_read_calendar().unwrap();
        assert_eq!(
            (cal.year, cal.month, cal.day, cal.hour, cal.minute, dst),
            (2024, 6, 17, 9, 15, 1)
        );
    }

    #[test]
    fn short_clock_reply_is_unexpected() {
        let mut m = monitor(
            Fake::new()
                .command(b"C211", b"C3111806")
                .command(b"C211", b"C3111806"),
        );
        assert!(matches!(
            m.date_and_time_read(),
            Err(Error::UnexpectedReply(_))
        ));
    }

    #[test]
    fn writes_the_clock() {
        let mut m = monitor(Fake::new().command(b"C212180611000A1E00", b"C31200180611010A1E00"));
        let cal = CalendarDateTime {
            year: 2024,
            month: 6,
            day: 17,
            hour: 10,
            minute: 30,
        };
        let t = m.date_and_time_write_calendar(&cal, 0).unwrap();
        assert_eq!((t.status, t.weekday), (0, 1));
    }

    #[test]
    fn clock_write_status_is_an_error() {
        let mut m = monitor(Fake::new().command(b"C212180611000A1E00", b"C31201180611010A1E00"));
        let cal = CalendarDateTime {
            year: 2024,
            month: 6,
            day: 17,
            hour: 10,
            minute: 30,
        };
        assert!(matches!(
            m.date_and_time_write_calendar(&cal, 0),
            Err(Error::CommandStatus(1))
        ));
    }

    #[test]
    fn clock_write_validates() {
        let mut m = monitor(Fake::new());
        let bad = DateTime {
            month: 13,
            day: 1,
            ..DateTime::default()
        };
        assert!(matches!(
            m.date_and_time_write(&bad),
            Err(Error::InvalidArgument(_))
        ));
        let cal = CalendarDateTime {
            year: 1999,
            month: 1,
            day: 1,
            hour: 0,
            minute: 0,
        };
        assert!(m.date_and_time_write_calendar(&cal, 0).is_err());
    }

    #[test]
    fn keeps_daylight_savings_setting() {
        let mut m = monitor(
            Fake::new()
                .command(b"C211", b"C31118061103090F01")
                .command(b"C212180611000A1E01", b"C31200180611010A1E01"),
        );
        let cal = CalendarDateTime {
            year: 2024,
            month: 6,
            day: 17,
            hour: 10,
            minute: 30,
        };
        let t = m
            .date_and_time_write_keep_daylight_savings_setting(&cal)
            .unwrap();
        assert_eq!(t.daylight_savings, 1);
    }

    const SCHEDULE_FIELDS: &[u8] = b"0208000F1E11010000000000000000";

    #[test]
    fn reads_a_schedule() {
        let reply = [b"C32103".as_slice(), SCHEDULE_FIELDS].concat();
        let mut m = monitor(Fake::new().command(b"C22103", &reply));
        let s = m.schedule_read(3).unwrap();
        assert_eq!(
            (
                s.program_no,
                s.turn_on_hour,
                s.turn_on_minute,
                s.turn_off_hour,
                s.turn_off_minute
            ),
            (3, 2, 8, 0, 0x0F)
        );
        assert_eq!((s.timer_input, s.week_setting, s.option), (0x1E, 0x11, 1));
        assert!(m.schedule_read(8).is_err());
    }

    #[test]
    fn writes_a_schedule() {
        let s = Schedule {
            program_no: 1,
            turn_on_hour: 8,
            turn_on_minute: 30,
            turn_off_hour: 18,
            turn_off_minute: 0,
            timer_input: 0x11,
            week_setting: 0x1F,
            option: 2,
            ..Schedule::default()
        };
        let mut m = monitor(Fake::new().command(
            b"C22201081E1200111F020000000000000000",
            b"C3220001081E1200111F020000000000000000",
        ));
        let out = m.schedule_write(1, &s).unwrap();
        assert_eq!(
            (out.status, out.turn_on_minute, out.week_setting),
            (0, 30, 0x1F)
        );
        let bad = Schedule {
            week_setting: 0x80,
            ..s
        };
        assert!(m.schedule_write(1, &bad).is_err());
    }

    #[test]
    fn enables_schedules() {
        let mut m = monitor(
            Fake::new()
                .command(b"C2150201", b"C315000201")
                .command(b"C23F0401", b"C33F000401"),
        );
        assert_eq!(m.schedule_enable_disable(2, 1).unwrap().enable_disable, 1);
        assert_eq!(
            m.advanced_schedule_enable_disable(4, 1).unwrap().program_no,
            4
        );
    }

    #[test]
    fn reads_an_advanced_schedule() {
        let mut m = monitor(Fake::new().command(b"C23D05", b"C33D0501081E111F050018061100000000"));
        // 34 bytes: prefix 4 + 15 fields.
        let s = m.advanced_schedule_read(5).unwrap();
        assert_eq!(
            (s.event, s.hour, s.minute, s.input, s.week),
            (1, 8, 30, 0x11, 0x1F)
        );
        assert_eq!((s.year, s.month, s.day), (2024, 6, 17));
        assert!(s.is_enabled() && s.is_every_day());
        assert_eq!(s.type_string(), "Every Day");
    }

    #[test]
    fn advanced_schedule_bad_event_is_unexpected() {
        let reply = b"C33D0503081E111F050018061100000000";
        let mut m = monitor(
            Fake::new()
                .command(b"C23D05", reply)
                .command(b"C23D05", reply),
        );
        assert!(matches!(
            m.advanced_schedule_read(5),
            Err(Error::UnexpectedReply(_))
        ));
    }

    #[test]
    fn writes_an_advanced_schedule() {
        let s = AdvancedSchedule {
            event: schedule::OFF_EVENT,
            hour: 22,
            minute: 0,
            input: 0x88,
            week: schedule::SATURDAY | schedule::SUNDAY,
            kind: advanced_schedule_set_type(schedule::SPECIFIC_DAYS, true),
            year: 2025,
            month: 1,
            day: 2,
            ..AdvancedSchedule::default()
        };
        let mut m = monitor(Fake::new().command(
            b"C23E000216008860060019010200000000",
            b"C33E00000216008860060019010200000000",
        ));
        let out = m.advanced_schedule_write(0, &s).unwrap();
        assert_eq!((out.year, out.kind), (2025, 6));
        assert!(out.is_every());
        assert_eq!(out.type_string(), "Every ");
    }

    #[test]
    fn reads_holidays() {
        // Single date with range: 2024-12-24 .. 12-26.
        let mut m = monitor(Fake::new().command(b"CA190007", b"CB19000703180C1800000C1A"));
        let h = m.holiday_read(7).unwrap();
        assert_eq!(
            (h.kind, h.year, h.month, h.day, h.end_month, h.end_day),
            (3, 2024, 12, 0x18, 12, 0x1A)
        );
        // Day of week: second Monday of October.
        let mut m = monitor(Fake::new().command(b"CA190001", b"CB19000104000A0002010000"));
        let h = m.holiday_read(1).unwrap();
        assert_eq!(
            (h.year, h.month, h.week_of_month, h.day_of_week),
            (0, 10, 2, 1)
        );
    }

    #[test]
    fn holiday_with_wrong_id_is_unexpected() {
        let reply = b"CB19000203180C1800000C1A";
        let mut m = monitor(
            Fake::new()
                .command(b"CA190007", reply)
                .command(b"CA190007", reply),
        );
        assert!(matches!(m.holiday_read(7), Err(Error::UnexpectedReply(_))));
    }

    #[test]
    fn writes_holidays() {
        let h = Holiday {
            kind: 0x02,
            year: 2024,
            month: 12,
            day: 25,
            ..Holiday::default()
        };
        let mut m =
            monitor(Fake::new().command(b"CA19010202180C19", b"CB1901000202180C1900000000"));
        let out = m.holiday_write(2, &h).unwrap();
        assert_eq!((out.status, out.day), (0, 25));
        let range = Holiday {
            kind: 0x01,
            year: 0,
            month: 7,
            end_month: 8,
            end_day: 3,
            ..Holiday::default()
        };
        let mut m =
            monitor(Fake::new().command(b"CA19010301000700000803", b"CB190100030100070000000000"));
        assert_eq!(m.holiday_write(3, &range).unwrap().kind, 1);
        assert!(m.holiday_write(51, &range).is_err());
    }

    #[test]
    fn weekend() {
        let mut m = monitor(
            Fake::new()
                .command(b"CA1A00", b"CB1A0060")
                .command(b"CA1A0160", b"CB1A010060"),
        );
        assert_eq!(m.weekend_read().unwrap().weekend, 0x60);
        let w = m.weekend_write(0x60).unwrap();
        assert_eq!((w.status, w.weekend), (0, 0x60));
    }

    #[test]
    fn daylight_savings() {
        let mut m = monitor(Fake::new().command(b"CA0100", b"CB01000003020102000B0101020001"));
        let d = m.daylight_savings_read().unwrap();
        assert_eq!(
            (d.begin_month, d.begin_day1, d.begin_day2, d.begin_time_hour),
            (3, 2, 1, 2)
        );
        assert_eq!((d.end_month, d.end_day1, d.time_difference), (11, 1, 1));
        let bad = DaylightSavings {
            time_difference: 4,
            ..d
        };
        assert!(matches!(
            m.daylight_savings_write(&bad),
            Err(Error::InvalidArgument(_))
        ));
    }

    #[test]
    fn daylight_savings_write_and_on_off() {
        let d = DaylightSavings {
            begin_month: 3,
            begin_day1: 2,
            begin_day2: 1,
            begin_time_hour: 2,
            begin_time_minute: 0,
            end_month: 11,
            end_day1: 1,
            end_day2: 1,
            end_time_hour: 2,
            end_time_minute: 0,
            time_difference: 1,
            status: 0,
        };
        let mut m = monitor(
            Fake::new()
                .command(b"CA010103020102000B0101020001", b"CB010100")
                .command(b"CA0102", b"CB01020001")
                .command(b"CA010301", b"CB010300")
                .command(b"CA0102", b"CB01020100"),
        );
        m.daylight_savings_write(&d).unwrap();
        assert_eq!(m.daylight_savings_on_off_read().unwrap(), 1);
        m.daylight_savings_on_off_write(1).unwrap();
        assert!(matches!(
            m.daylight_savings_on_off_read(),
            Err(Error::CommandStatus(1))
        ));
        assert!(m.daylight_savings_on_off_write(2).is_err());
    }

    #[test]
    fn read_schedules_starts_at_zero() {
        let mut fake = Fake::new();
        for n in 0..=6u8 {
            let req = format!("C221{n:02X}");
            let reply = format!("C321{n:02X}{}", String::from_utf8_lossy(SCHEDULE_FIELDS));
            fake = fake.command(req.as_bytes(), reply.as_bytes());
        }
        let mut m = monitor(fake);
        let all = m.read_schedules().unwrap();
        assert_eq!(all.len(), 7);
        assert_eq!(all[6].program_no, 6);
    }

    #[test]
    fn schedule_helpers() {
        assert_eq!(
            advanced_schedule_week_string(0x7F),
            "Mon, Tues, Wed, Thurs, Fri, Sat, Sun"
        );
        assert_eq!(advanced_schedule_week_string(0x18), "Thurs, Fri");
        assert_eq!(advanced_schedule_week_string(0), "");
        assert_eq!(advanced_schedule_set_type(schedule::WEEKDAYS, false), 0x08);
        assert_eq!(
            advanced_schedule_set_week(&[schedule::MONDAY, schedule::FRIDAY, schedule::MONDAY]),
            0x11
        );
        let empty = AdvancedSchedule {
            hour: 24,
            minute: 60,
            ..AdvancedSchedule::default()
        };
        assert!(empty.is_empty());
        let s = AdvancedSchedule {
            kind: schedule::HOLIDAYS | schedule::ONE_DAY,
            ..AdvancedSchedule::default()
        };
        assert!(s.is_holidays() && s.is_one_day() && !s.is_weekends() && !s.is_weekdays());
        assert_eq!(s.type_string(), "Holidays");
        let s = AdvancedSchedule {
            kind: schedule::SPECIFIC_DAYS,
            ..AdvancedSchedule::default()
        };
        assert!(s.is_specific_days());
        assert_eq!(s.type_string(), "Specific Days");
    }
}

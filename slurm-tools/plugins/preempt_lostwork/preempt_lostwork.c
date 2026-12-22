/*****************************************************************************\
 *  preempt_lostwork.c - choose preemption victims by the work they would lose
 *
 *  Copyright (C) Wirewalk LLC.
 *  Derived from Slurm's preempt/qos and preempt/partition_prio plugins,
 *  Copyright (C) SchedMD LLC and others.
 *
 *  This program is free software; you can redistribute it and/or modify it
 *  under the terms of the GNU General Public License as published by the
 *  Free Software Foundation; either version 2 of the License, or (at your
 *  option) any later version. It is distributed WITHOUT ANY WARRANTY; see
 *  the GNU General Public License for details.
 *
 *  Who may preempt whom is decided exactly as the stock plugins decide it:
 *  by QOS when both jobs have one and the preemptor's QOS lists the other,
 *  otherwise by partition PriorityTier. What changes is the ORDER in which
 *  eligible victims are taken. Within a tier, the job that would lose the
 *  fewest node-minutes of work goes first, where lost work is the time since
 *  the job's last checkpoint (or its start, if it never reported one) times
 *  its node count.
 *
 *  A job reports a checkpoint by putting "ckpt=<unix time>" in its comment
 *  or extra field:
 *      scontrol update JobId=$SLURM_JOB_ID Comment="ckpt=$(date +%s)"
 *
 *  slurm.conf:  PreemptType=preempt/lostwork
 *  Do not set PreemptParameters=youngest_first with this plugin; that option
 *  bypasses the plugin's ordering.
\*****************************************************************************/

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#include "slurm/slurm_errno.h"

#include "src/common/bitstring.h"
#include "src/common/list.h"
#include "src/common/log.h"
#include "src/common/plugin.h"
#include "src/common/xstring.h"

#include "src/interfaces/preempt.h"

#include "src/slurmctld/slurmctld.h"
#include "src/slurmctld/job_scheduler.h"

const char plugin_name[] = "Preempt by least lost work plugin";
const char plugin_type[] = "preempt/lostwork";
const uint32_t plugin_version = SLURM_VERSION_NUMBER;

extern bool preempt_p_preemptable(job_record_t *preemptee,
				  job_record_t *preemptor);

static bool _use_qos(job_record_t *preemptee, job_record_t *preemptor)
{
	return (preemptee->qos_ptr && preemptor->qos_ptr &&
		preemptor->qos_ptr->preempt_bitstr);
}

/* Last checkpoint time the job reported, or 0. */
static time_t _ckpt_time(const char *s)
{
	const char *p;

	while (s && (p = strstr(s, "ckpt="))) {
		if ((p == s) || !((p[-1] >= 'a' && p[-1] <= 'z') ||
				  (p[-1] >= 'A' && p[-1] <= 'Z') ||
				  (p[-1] == '_'))) {
			char *end = NULL;
			long long v = strtoll(p + 5, &end, 10);
			if (end != (p + 5) && v > 0)
				return (time_t) v;
		}
		s = p + 5;
	}
	return 0;
}

/* Node-minutes of work the job loses if it is preempted now. */
static uint32_t _lost_node_minutes(job_record_t *job_ptr)
{
	time_t now = time(NULL);
	time_t since = job_ptr->start_time;
	time_t ckpt = _ckpt_time(job_ptr->comment);
	time_t ckpt2 = _ckpt_time(job_ptr->extra);
	uint64_t lost;
	uint32_t nodes = job_ptr->node_cnt ? job_ptr->node_cnt : 1;

	if (ckpt2 > ckpt)
		ckpt = ckpt2;
	/* Ignore marks from the future or from before this run started. */
	if ((ckpt > since) && (ckpt <= (now + 60)))
		since = ckpt;
	if (!since || (since > now))
		return 0;

	lost = ((uint64_t) (now - since) * nodes) / 60;
	return (lost > 0xffff) ? 0xffff : (uint32_t) lost;
}

extern uint16_t preempt_p_get_mode(job_record_t *job_ptr)
{
	uint16_t mode = slurm_conf.preempt_mode;

	if (job_ptr->qos_ptr && job_ptr->qos_ptr->preempt_mode)
		mode = job_ptr->qos_ptr->preempt_mode;
	else if (job_ptr->part_ptr &&
		 (job_ptr->part_ptr->preempt_mode != NO_VAL16))
		mode = job_ptr->part_ptr->preempt_mode;

	mode &= ~PREEMPT_MODE_GANG;
	mode &= ~PREEMPT_MODE_PRIORITY;
	mode &= ~PREEMPT_MODE_WITHIN;

	return mode;
}

/*
 * Sort key for preemption candidates; the lowest value is preempted first.
 * High 16 bits: QOS priority (or partition PriorityTier), as in the stock
 * plugins, so a lower tier is always taken before a higher one.
 * Low 16 bits: node-minutes of work lost.
 */
extern uint32_t preempt_p_get_prio(job_record_t *job_ptr)
{
	uint32_t tier = 0;

	if (job_ptr->qos_ptr)
		tier = job_ptr->qos_ptr->priority;
	else if (job_ptr->part_ptr)
		tier = job_ptr->part_ptr->priority_tier;
	if (tier > 0xffff)
		tier = 0xffff;

	return (tier << 16) + _lost_node_minutes(job_ptr);
}

extern uint32_t preempt_p_get_grace_time(job_record_t *job_ptr)
{
	if (job_ptr->qos_ptr && job_ptr->qos_ptr->grace_time)
		return job_ptr->qos_ptr->grace_time;
	if (job_ptr->part_ptr)
		return job_ptr->part_ptr->grace_time;
	return 0;
}

extern int init(void)
{
	verbose("%s loaded", plugin_type);
	return SLURM_SUCCESS;
}

extern void fini(void)
{
	return;
}

extern bool preempt_p_job_preempt_check(job_queue_rec_t *preemptor,
					job_queue_rec_t *preemptee)
{
	return preempt_p_preemptable(preemptee->job_ptr, preemptor->job_ptr);
}

static bool _qos_preemptable(job_record_t *preemptee, job_record_t *preemptor)
{
	slurmdb_qos_rec_t *qos_ee = preemptee->qos_ptr;
	slurmdb_qos_rec_t *qos_or = preemptor->qos_ptr;

	if (qos_or->id == qos_ee->id) {
		if ((qos_or->preempt_mode & PREEMPT_MODE_WITHIN) ||
		    (slurm_conf.preempt_mode & PREEMPT_MODE_WITHIN))
			return (preemptor->priority > preemptee->priority);
		return false;
	} else if (!bit_test(qos_or->preempt_bitstr, qos_ee->id)) {
		return false;
	}

	if ((qos_or->preempt_mode & PREEMPT_MODE_PRIORITY) ||
	    (slurm_conf.preempt_mode & PREEMPT_MODE_PRIORITY))
		return (preemptor->priority > preemptee->priority);

	return true;
}

static bool _part_preemptable(job_record_t *preemptee, job_record_t *preemptor)
{
	if (!preemptor->part_ptr || !preemptee->part_ptr)
		return false;
	if (((preemptor->part_ptr->preempt_mode != NO_VAL16) &&
	     (preemptor->part_ptr->preempt_mode & PREEMPT_MODE_PRIORITY)) ||
	    (slurm_conf.preempt_mode & PREEMPT_MODE_PRIORITY))
		if (preemptor->priority < preemptee->priority)
			return false;
	if ((preemptee->part_ptr->priority_tier >=
	     preemptor->part_ptr->priority_tier) ||
	    (preemptee->part_ptr->preempt_mode == PREEMPT_MODE_OFF))
		return false;
	return true;
}

extern bool preempt_p_preemptable(job_record_t *preemptee,
				  job_record_t *preemptor)
{
	if (_use_qos(preemptee, preemptor))
		return _qos_preemptable(preemptee, preemptor);
	return _part_preemptable(preemptee, preemptor);
}

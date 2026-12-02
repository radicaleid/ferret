#!/usr/bin/perl
# ferret_label.pl - stamp every line read on stdin like the PanDA pilot wrapper does:
#     "YYYY-MM-DD HH:MM:SS,mmm [task N] <line>"   (UTC; N = $FERRET_TASK, default 0)
# When the copies of a job were started by a launcher that prefixes each line with its rank (Crux:
# mpiexec --label, "3: <line>"), $FERRET_LABEL_RANK_RE matches that prefix: its first group is the
# task, and the prefix is taken off the line.
#
# Sent with the job as a file (not inlined into the job script), so no shell quoting or template
# rendering on the way can change it (Perlmutter 2026-11-25, job 61978507: the inlined `perl -e`
# code arrived altered and perl refused to compile it). Output is flushed line by line, so lines
# from stdout and stderr stay in order; a last line without a newline gets one.
use strict;
use warnings;
use POSIX qw(strftime);
use Time::HiRes qw(time);

$| = 1;                                          # flush each line: the job may be killed at any time
my $task = defined $ENV{FERRET_TASK} && length $ENV{FERRET_TASK} ? $ENV{FERRET_TASK} : 0;
my $rank_re = $ENV{FERRET_LABEL_RANK_RE};
$rank_re = qr/$rank_re/ if defined $rank_re && length $rank_re;

while (my $line = <STDIN>) {
    my $now = time;
    my $ms  = int(($now - int($now)) * 1000);
    $line .= "\n" unless $line =~ /\n\z/;
    my $who = $task;
    if (ref $rank_re && $line =~ $rank_re) {     # "3: <line>" from task 3
        $who = $1;
        $line = substr($line, $+[0]);
    }
    printf "%s,%03d [task %s] %s", strftime("%Y-%m-%d %H:%M:%S", gmtime($now)), $ms, $who, $line;
}

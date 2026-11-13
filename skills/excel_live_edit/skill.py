"""Excel Live Edit — change a workbook that is OPEN in Excel, and see it change on screen.

Maya's built-in spreadsheet tool writes the file on disk, so it has to refuse while Excel holds
the file open. This skill talks to the running Excel instead (through Windows PowerShell, which
every Windows PC has): add a column, move or delete a column, clear or set a cell for the row
that matches a name, add a row, sort, set cells. No pip packages.

stdin: JSON. Empty stdin = list the open workbooks and the active sheet's columns.

    {"file": "Sales",                      optional: part of the open workbook's name, or a full path
                                           (a path that is not open yet is opened). Default: the active one.
     "sheet": "Orders",                    optional. Default: the active sheet.
     "save": true,                         optional. Default true (only when the workbook has a file).
     "ops": [
       {"op": "info"},
       {"op": "add_column", "header": "Rating", "values": [4.5, 3.9], "before": "Status"},
       {"op": "add_column", "header": "Total", "formula": "=F{row}*G{row}", "after": "Price"},
       {"op": "add_column", "header": "Checked", "value": "No"},
       {"op": "move_column", "column": "Rating", "before": "Status"},
       {"op": "delete_column", "column": "Rating"},
       {"op": "rename_column", "column": "Qty", "to": "Quantity"},
       {"op": "clear_where", "match_column": "Customer", "equals": "Diya Patel", "target_column": "Rating"},
       {"op": "set_where", "match_column": "Customer", "equals": "Diya Patel", "target_column": "Status", "value": "Delivered"},
       {"op": "set_cells", "cells": {"B2": 100, "C2": "Paid"}},
       {"op": "add_row", "values": ["ORD-2001", "2026-11-13", "Asha Rao"]},
       {"op": "sort", "column": "Total", "descending": true}
     ]}

A column is named by its header text ("Status"), its letter ("K") or its number (11).
"""
import json
import os
import re
import subprocess
import sys
import tempfile

PS_SCRIPT = r'''
$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch {}
$out = New-Object System.Collections.Generic.List[string]
function Say([string]$m) { $out.Add($m) }
function Finish { foreach ($l in $out) { [Console]::Out.WriteLine($l) }; exit 0 }
function Has($o, [string]$n) { return ($null -ne $o) -and ($o.PSObject.Properties.Name -contains $n) }
# A value read from JSON is wrapped (and a number may be a Decimal or Int64): Excel's COM layer takes neither.
function Raw($v) {
  if ($null -eq $v) { return $null }
  $b = $v.PSObject.BaseObject
  if ($b -is [decimal] -or $b -is [long] -or $b -is [int] -or $b -is [single]) { return [double]$b }
  return $b
}
# Property writes go through IDispatch directly. PowerShell's own COM binder remembers the type of the first value
# it wrote to a property and then refuses the next type ("cannot cast Double to String"), which broke every sheet
# with a text column and a number column.
function Set-Prop($obj, [string]$name, $value) {
  $a = New-Object 'object[]' 1
  if ($value -is [array]) { $a.SetValue($value, 0) } elseif ($null -ne $value) { $a.SetValue((Raw $value), 0) }
  [void]$obj.GetType().InvokeMember($name, [Reflection.BindingFlags]::SetProperty, $null, $obj, $a)
}

$rotSrc = @"
using System; using System.Collections.Generic; using System.Runtime.InteropServices; using System.Runtime.InteropServices.ComTypes;
public static class MayaRot {
  [DllImport("ole32.dll")] static extern int GetRunningObjectTable(int reserved, out IRunningObjectTable rot);
  [DllImport("ole32.dll")] static extern int CreateBindCtx(int reserved, out IBindCtx ctx);
  public static List<object> Objects() {
    var list = new List<object>();
    IRunningObjectTable rot; IEnumMoniker en; IBindCtx ctx;
    if (GetRunningObjectTable(0, out rot) != 0) return list;
    CreateBindCtx(0, out ctx);
    rot.EnumRunning(out en);
    IMoniker[] m = new IMoniker[1];
    while (en.Next(1, m, IntPtr.Zero) == 0) {
      try { object o; rot.GetObject(m[0], out o); if (o != null) list.Add(o); } catch {}
    }
    return list;
  }
}
"@

function Get-Workbooks {
  $list = New-Object System.Collections.ArrayList
  $seen = @{}
  $apps = New-Object System.Collections.ArrayList
  try { [void]$apps.Add([Runtime.InteropServices.Marshal]::GetActiveObject('Excel.Application')) } catch {}
  try {
    if (-not ('MayaRot' -as [type])) { Add-Type -TypeDefinition $rotSrc }
    foreach ($o in [MayaRot]::Objects()) {
      try {
        if ($o.Name -eq 'Microsoft Excel') { [void]$apps.Add($o) }
        elseif ($o.Application.Name -eq 'Microsoft Excel' -and $null -ne $o.Saved) {
          $k = [string]$o.FullName
          if (-not $seen.ContainsKey($k)) { $seen[$k] = 1; [void]$list.Add($o) }
        }
      } catch {}
    }
  } catch {}
  foreach ($a in $apps) {
    try { foreach ($w in $a.Workbooks) { $k = [string]$w.FullName; if (-not $seen.ContainsKey($k)) { $seen[$k] = 1; [void]$list.Add($w) } } } catch {}
  }
  return ,$list
}

function Find-Workbook($books, [string]$want) {
  if (-not $want) {
    foreach ($b in $books) { try { $a = $b.Application.ActiveWorkbook; if ($null -ne $a) { return $a } } catch {} }
    if ($books.Count) { return $books[0] }
    return $null
  }
  $leaf = [IO.Path]::GetFileName($want)
  foreach ($b in $books) { if ([string]$b.FullName -ieq $want) { return $b } }
  foreach ($b in $books) { if ([string]$b.Name -ieq $leaf) { return $b } }
  foreach ($b in $books) { if ([IO.Path]::GetFileNameWithoutExtension([string]$b.Name) -ieq [IO.Path]::GetFileNameWithoutExtension($leaf)) { return $b } }
  foreach ($b in $books) { if (([string]$b.Name).ToLower().Contains($leaf.ToLower())) { return $b } }
  return $null
}

function Get-Ctx($ws) {
  $ur = $ws.UsedRange
  $r0 = $ur.Row; $c0 = $ur.Column; $nc = $ur.Columns.Count; $r1 = $r0 + $ur.Rows.Count - 1
  $need = [Math]::Min($nc, [Math]::Max(2, [int][Math]::Ceiling($nc * 0.6)))
  $hr = $r0
  for ($r = $r0; $r -le [Math]::Min($r1, $r0 + 9); $r++) {
    $n = [int]$ws.Application.WorksheetFunction.CountA($ws.Range($ws.Cells.Item($r, $c0), $ws.Cells.Item($r, $c0 + $nc - 1)))
    if ($n -ge $need) { $hr = $r; break }
  }
  $heads = New-Object 'string[]' $nc
  $v = $ws.Range($ws.Cells.Item($hr, $c0), $ws.Cells.Item($hr, $c0 + $nc - 1)).Value2
  if ($nc -eq 1) { $heads[0] = ([string]$v).Trim() } else { for ($i = 1; $i -le $nc; $i++) { $heads[$i - 1] = ([string]$v[1, $i]).Trim() } }
  return @{ Ws = $ws; R0 = $r0; R1 = $r1; C0 = $c0; C1 = $c0 + $nc - 1; Hr = $hr; Headers = $heads }
}

function Col-Letter($ws, [int]$n) { return (([string]$ws.Cells.Item(1, $n).Address($false, $false)) -replace '\d', '') }

function Resolve-Col($ctx, $ref) {
  if ($null -eq $ref) { return 0 }
  $s = ([string]$ref).Trim()
  if (-not $s) { return 0 }
  for ($i = 0; $i -lt $ctx.Headers.Length; $i++) { if ($ctx.Headers[$i] -ieq $s) { return $ctx.C0 + $i } }
  if ($s -match '^\d+$') { return [int]$s }
  if ($s -match '^[A-Za-z]{1,3}$') { try { return [int]$ctx.Ws.Range($s + '1').Column } catch {} }
  for ($i = 0; $i -lt $ctx.Headers.Length; $i++) { if ($ctx.Headers[$i] -and $ctx.Headers[$i].ToLower().Contains($s.ToLower())) { return $ctx.C0 + $i } }
  return 0
}

function Col-Name($ctx, [int]$c) {
  $i = $c - $ctx.C0
  if ($i -ge 0 -and $i -lt $ctx.Headers.Length -and $ctx.Headers[$i]) { return "'" + $ctx.Headers[$i] + "' (" + (Col-Letter $ctx.Ws $c) + ")" }
  return "column " + (Col-Letter $ctx.Ws $c)
}

function Col-Texts($ws, [int]$col, [int]$ra, [int]$rb) {
  $n = $rb - $ra + 1
  if ($n -le 0) { return ,@() }
  $res = New-Object 'string[]' $n
  $v = $ws.Range($ws.Cells.Item($ra, $col), $ws.Cells.Item($rb, $col)).Value2
  if ($n -eq 1) { $res[0] = ([string]$v).Trim() } else { for ($i = 1; $i -le $n; $i++) { $res[$i - 1] = ([string]$v[$i, 1]).Trim() } }
  return ,$res
}

# One column of the TABLE (header row to last row), not the whole sheet column: a merged title banner above the
# header makes Excel refuse whole-column inserts and moves ("We can't do that to a merged cell").
# (the leading comma: a Range is enumerable, and PowerShell would otherwise hand back its cells one by one)
function Tab-Col($ctx, [int]$c) { return ,($ctx.Ws.Range($ctx.Ws.Cells.Item($ctx.Hr, $c), $ctx.Ws.Cells.Item($ctx.R1, $c))) }

# Whole sheet columns are moved when nothing stands in the way (the filter and the widths come along). With a merged
# banner above the header only the table's own cells are shifted; Excel will not shift cells inside a filter, so the
# filter is taken off first and Refit-Filter puts it back over the new shape.
$script:hadFilter = $false
function Table-Mode($ctx) {
  if ($ctx.Hr -le $ctx.R0) { return $false }
  try { $m = $ctx.Ws.Range($ctx.Ws.Cells.Item($ctx.R0, $ctx.C0), $ctx.Ws.Cells.Item($ctx.Hr - 1, $ctx.C1)).MergeCells; if ($m -eq $false) { return $false } } catch {}
  try { if ($ctx.Ws.AutoFilterMode) { $script:hadFilter = $true; $ctx.Ws.AutoFilterMode = $false } } catch {}
  return $true
}

function Refit-Filter($ws) {
  try {
    if ($ws.AutoFilterMode -or $script:hadFilter) {
      $script:hadFilter = $false
      $c = Get-Ctx $ws
      $ws.AutoFilterMode = $false
      [void]$ws.Range($ws.Cells.Item($c.Hr, $c.C0), $ws.Cells.Item($c.R1, $c.C1)).AutoFilter()
    }
  } catch {}
}

function Where-Rows($ctx, $op) {
  # rows (sheet row numbers) whose match column equals / contains the wanted text; also near misses to offer
  $mc = Resolve-Col $ctx $op.match_column
  if (-not $mc) { throw "match_column '" + $op.match_column + "' is sheet me nahi mila. Columns: " + ($ctx.Headers -join ', ') }
  $texts = Col-Texts $ctx.Ws $mc ($ctx.Hr + 1) $ctx.R1
  $rows = New-Object System.Collections.ArrayList
  $want = ''; $mode = 'equals'
  if (Has $op 'equals') { $want = ([string]$op.equals).Trim() } elseif (Has $op 'contains') { $want = ([string]$op.contains).Trim(); $mode = 'contains' }
  if (-not $want) { throw "kis row ke liye? 'equals' ya 'contains' do." }
  for ($i = 0; $i -lt $texts.Length; $i++) {
    if (($mode -eq 'equals' -and $texts[$i] -ieq $want) -or ($mode -eq 'contains' -and $texts[$i].ToLower().Contains($want.ToLower()))) { [void]$rows.Add($ctx.Hr + 1 + $i) }
  }
  $near = @()
  if ($rows.Count -eq 0) {
    $tok = ($want -split '\s+')
    $near = @($texts | Where-Object { $t = $_; $t -and (@($tok | Where-Object { $_.Length -ge 3 -and $t.ToLower().Contains($_.ToLower().Substring(0, 3)) }).Count -ge 1) } | Select-Object -Unique | Select-Object -First 6)
  }
  return @{ Rows = $rows; Near = $near; Want = $want; Mc = $mc }
}

# ---------------------------------------------------------------- main
try {
  $job = Get-Content -Raw -Encoding UTF8 $env:MAYA_XL_JOB | ConvertFrom-Json
  $want = ''; if (Has $job 'file') { $want = ([string]$job.file).Trim() }
  $books = Get-Workbooks
  $wb = Find-Workbook $books $want
  if ($null -eq $wb -and $want -and (Test-Path -LiteralPath $want -PathType Leaf)) {
    Start-Process -FilePath $want
    for ($t = 0; $t -lt 12 -and $null -eq $wb; $t++) { Start-Sleep -Milliseconds 600; $books = Get-Workbooks; $wb = Find-Workbook $books $want }
    if ($null -ne $wb) { Say ("'" + $wb.Name + "' Excel me khol di.") }
  }
  if ($null -eq $wb) {
    if ($books.Count -eq 0) { Say "Excel me abhi koi workbook khuli nahi mili. Pehle file Excel me kholo (ya 'file' me poora path do), phir dobara bolo." }
    else { Say ("'" + $want + "' naam ki workbook khuli nahi hai. Khuli hui: " + (($books | ForEach-Object { $_.Name }) -join ', ')) }
    Finish
  }
  $ws = $null
  if ((Has $job 'sheet') -and $job.sheet) {
    foreach ($s in $wb.Worksheets) { if ([string]$s.Name -ieq [string]$job.sheet) { $ws = $s } }
    if ($null -eq $ws) { Say ("Sheet '" + $job.sheet + "' nahi mili. Sheets: " + (($wb.Worksheets | ForEach-Object { $_.Name }) -join ', ')); Finish }
  } else { $ws = $wb.ActiveSheet }

  $ops = @(); if (Has $job 'ops') { $ops = @($job.ops) }
  if ($ops.Count -eq 0) { $ops = @([pscustomobject]@{ op = 'info' }) }
  $changed = $false

  foreach ($op in $ops) {
    $name = ([string]$op.op).ToLower().Trim()
    $ctx = Get-Ctx $ws
    try {
      switch ($name) {
        'info' {
          Say ("Workbook: " + $wb.Name + " | sheet: " + $ws.Name + " | " + ($ctx.R1 - $ctx.Hr) + " data rows, " + $ctx.Headers.Length + " columns (header row " + $ctx.Hr + ").")
          $parts = @(); for ($i = 0; $i -lt $ctx.Headers.Length; $i++) { $parts += ((Col-Letter $ws ($ctx.C0 + $i)) + "=" + $ctx.Headers[$i]) }
          Say ("Columns: " + ($parts -join ', '))
          if ($books.Count -gt 1) { Say ("Khuli workbooks: " + (($books | ForEach-Object { $_.Name }) -join ', ')) }
        }
        'add_column' {
          $pos = $ctx.C1 + 1
          if ((Has $op 'before') -and $op.before) { $p = Resolve-Col $ctx $op.before; if (-not $p) { throw "'" + $op.before + "' column nahi mila. Columns: " + ($ctx.Headers -join ', ') }; $pos = $p }
          elseif ((Has $op 'after') -and $op.after) { $p = Resolve-Col $ctx $op.after; if (-not $p) { throw "'" + $op.after + "' column nahi mila. Columns: " + ($ctx.Headers -join ', ') }; $pos = $p + 1 }
          if ($pos -le $ctx.C1) { if (Table-Mode $ctx) { [void](Tab-Col $ctx $pos).Insert(-4161) } else { [void]$ws.Columns.Item($pos).Insert() } }
          $nb = $pos - 1; if ($nb -lt $ctx.C0) { $nb = $pos + 1 }
          $dst = $ws.Range($ws.Cells.Item($ctx.Hr, $pos), $ws.Cells.Item($ctx.R1, $pos))
          if ($ctx.R1 -ge $ctx.Hr -and $nb -ge 1) {
            # the neighbour's look (fill, border, font) without its values, rules or number format; no clipboard used
            [void]$ws.Range($ws.Cells.Item($ctx.Hr, $nb), $ws.Cells.Item($ctx.R1, $nb)).Copy($dst)
            [void]$dst.ClearContents()
            try { [void]$dst.FormatConditions.Delete() } catch {}
            if ($ctx.R1 -gt $ctx.Hr) { Set-Prop $ws.Range($ws.Cells.Item($ctx.Hr + 1, $pos), $ws.Cells.Item($ctx.R1, $pos)) 'NumberFormat' 'General' }
          }
          $hdr = ''; if (Has $op 'header') { $hdr = [string]$op.header }
          Set-Prop $ws.Cells.Item($ctx.Hr, $pos) 'Value2' $hdr
          $n = $ctx.R1 - $ctx.Hr; $filled = 0
          if ($n -gt 0) {
            $body = $ws.Range($ws.Cells.Item($ctx.Hr + 1, $pos), $ws.Cells.Item($ctx.R1, $pos))
            if ((Has $op 'formula') -and $op.formula) {
              # written for the first data row; Excel shifts the row numbers itself as it fills down
              Set-Prop $body 'Formula' (([string]$op.formula).Replace('{row}', [string]($ctx.Hr + 1))); $filled = $n
            } elseif (Has $op 'values') {
              $vals = @($op.values); $arr = New-Object 'object[,]' $n, 1
              for ($i = 0; $i -lt $n; $i++) { if ($i -lt $vals.Count) { $arr.SetValue((Raw $vals[$i]), $i, 0); $filled++ } }
              Set-Prop $body 'Value2' $arr
            } elseif (Has $op 'value') { Set-Prop $body 'Value2' $op.value; $filled = $n }
          }
          try { [void]$ws.Columns.Item($pos).AutoFit() } catch {}
          Refit-Filter $ws
          Say ("'" + $hdr + "' column " + (Col-Letter $ws $pos) + " me jod diya, " + $filled + " rows bhari.")
          $changed = $true
        }
        'move_column' {
          $s = Resolve-Col $ctx $op.column
          if (-not $s) { throw "'" + $op.column + "' column nahi mila. Columns: " + ($ctx.Headers -join ', ') }
          $t = 0
          if ((Has $op 'before') -and $op.before) { $t = Resolve-Col $ctx $op.before; if (-not $t) { throw "'" + $op.before + "' column nahi mila." } }
          elseif ((Has $op 'after') -and $op.after) { $t = Resolve-Col $ctx $op.after; if (-not $t) { throw "'" + $op.after + "' column nahi mila." }; $t = $t + 1 }
          else { throw "kahan le jana hai? 'before' ya 'after' do." }
          $label = Col-Name $ctx $s
          if ($t -eq $s -or $t -eq $s + 1) { Say ($label + " pehle se wahin hai, kuch nahi badla.") }
          else {
            $lo = [Math]::Min($s, $t); $hi = [Math]::Max($s, $t)
            if (Table-Mode $ctx) {
              [void](Tab-Col $ctx $t).Insert(-4161)
              if ($t -le $s) { $s = $s + 1 }
              [void](Tab-Col $ctx $s).Cut((Tab-Col $ctx $t))
              [void](Tab-Col $ctx $s).Delete(-4159)
              $final = $t; if ($s -lt $t) { $final = $t - 1 }
              try { [void]$ws.Range($ws.Columns.Item($lo), $ws.Columns.Item($hi)).AutoFit() } catch {}
            } else {
              $w = $ws.Columns.Item($s).ColumnWidth
              [void]$ws.Columns.Item($t).Insert()
              if ($t -le $s) { $s = $s + 1 }
              [void]$ws.Columns.Item($s).Cut($ws.Columns.Item($t))
              [void]$ws.Columns.Item($s).Delete()
              $final = $t; if ($s -lt $t) { $final = $t - 1 }
              try { Set-Prop $ws.Columns.Item($final) 'ColumnWidth' $w } catch {}
            }
            Refit-Filter $ws
            Say ($label + " ab column " + (Col-Letter $ws $final) + " me hai.")
            $changed = $true
          }
        }
        'delete_column' {
          $c = Resolve-Col $ctx $op.column
          if (-not $c) { throw "'" + $op.column + "' column nahi mila. Columns: " + ($ctx.Headers -join ', ') }
          $label = Col-Name $ctx $c
          if (Table-Mode $ctx) { [void](Tab-Col $ctx $c).Delete(-4159) } else { [void]$ws.Columns.Item($c).Delete() }; Refit-Filter $ws
          Say ($label + " hata diya."); $changed = $true
        }
        'rename_column' {
          $c = Resolve-Col $ctx $op.column
          if (-not $c) { throw "'" + $op.column + "' column nahi mila. Columns: " + ($ctx.Headers -join ', ') }
          Set-Prop $ws.Cells.Item($ctx.Hr, $c) 'Value2' ([string](Raw $op.to))
          Say ((Col-Name $ctx $c) + " ka naam ab '" + $op.to + "' hai."); $changed = $true
        }
        { $_ -eq 'clear_where' -or $_ -eq 'set_where' } {
          $tc = Resolve-Col $ctx $op.target_column
          if (-not $tc) { throw "target_column '" + $op.target_column + "' nahi mila. Columns: " + ($ctx.Headers -join ', ') }
          $hit = Where-Rows $ctx $op
          if ($hit.Rows.Count -eq 0) {
            $m = "'" + $hit.Want + "' " + (Col-Name $ctx $hit.Mc) + " me nahi mila, kuch nahi badla."
            if ($hit.Near.Count) { $m += " Milte-julte: " + ($hit.Near -join ', ') + "." }
            Say $m
          } else {
            foreach ($r in $hit.Rows) { if ($name -eq 'clear_where') { [void]$ws.Cells.Item($r, $tc).ClearContents() } else { Set-Prop $ws.Cells.Item($r, $tc) 'Value2' $op.value } }
            $what = "khali kar diya"; if ($name -eq 'set_where') { $what = "'" + [string]$op.value + "' kar diya" }
            Say ("'" + $hit.Want + "' ki " + $hit.Rows.Count + " row me " + (Col-Name $ctx $tc) + " " + $what + " (row " + (($hit.Rows | ForEach-Object { [string]$_ }) -join ', ') + ").")
            $changed = $true
          }
        }
        'set_cells' {
          $k = 0
          foreach ($p in $op.cells.PSObject.Properties) {
            $v = Raw $p.Value
            if ($v -is [string] -and $v.StartsWith('=')) { Set-Prop $ws.Range($p.Name) 'Formula' $v } else { Set-Prop $ws.Range($p.Name) 'Value2' $v }
            $k++
          }
          Say ([string]$k + " cell badal diye."); if ($k) { $changed = $true }
        }
        'add_row' {
          $vals = @($op.values)
          if ($vals.Count -eq 0) { throw "nayi row ke 'values' do." }
          $r = $ctx.R1 + 1
          if ($ctx.R1 -gt $ctx.Hr) {
            [void]$ws.Range($ws.Cells.Item($ctx.R1, $ctx.C0), $ws.Cells.Item($ctx.R1, $ctx.C1)).Copy($ws.Range($ws.Cells.Item($r, $ctx.C0), $ws.Cells.Item($r, $ctx.C1)))
            [void]$ws.Range($ws.Cells.Item($r, $ctx.C0), $ws.Cells.Item($r, $ctx.C1)).ClearContents()
          }
          for ($i = 0; $i -lt $vals.Count; $i++) {
            $v = Raw $vals[$i]
            if ($v -is [string] -and $v.StartsWith('=')) { Set-Prop $ws.Cells.Item($r, $ctx.C0 + $i) 'Formula' $v } else { Set-Prop $ws.Cells.Item($r, $ctx.C0 + $i) 'Value2' $v }
          }
          Refit-Filter $ws
          Say ("Nayi row " + $r + " jod di (" + $vals.Count + " cell).") ; $changed = $true
        }
        'sort' {
          $c = Resolve-Col $ctx $op.column
          if (-not $c) { throw "'" + $op.column + "' column nahi mila. Columns: " + ($ctx.Headers -join ', ') }
          $ord = 1; if ((Has $op 'descending') -and $op.descending) { $ord = 2 }
          $rng = $ws.Range($ws.Cells.Item($ctx.Hr, $ctx.C0), $ws.Cells.Item($ctx.R1, $ctx.C1))
          $m = [Type]::Missing
          [void]$rng.Sort($ws.Cells.Item($ctx.Hr, $c), $ord, $m, $m, 1, $m, 1, 1)
          $how = "chhote se bade"; if ($ord -eq 2) { $how = "bade se chhote" }
          Say ((Col-Name $ctx $c) + " ke hisaab se sort kar diya, " + $how + "."); $changed = $true
        }
        default { Say ("'" + $name + "' op main nahi jaanti. Ops: info, add_column, move_column, delete_column, rename_column, clear_where, set_where, set_cells, add_row, sort.") }
      }
    } catch {
      $msg = $_.Exception.Message
      if ($msg -match '800AC472|0x800A03EC.*edit') { $msg = "Excel abhi vyast hai (koi cell edit ho raha hai ya dialog khula hai). Enter/Esc dabake dobara bolo." }
      Say ("Ruk gayi, '" + $name + "' nahi ho paya: " + $msg)
      break
    }
  }

  if ($changed) {
    $save = $true; if (Has $job 'save') { $save = [bool]$job.save }
    if ($save -and [string]$wb.Path) {
      try { $wb.Save(); Say "File save ho gayi." } catch { Say ("Badlav ho gaye par save nahi hua: " + $_.Exception.Message) }
    } elseif (-not [string]$wb.Path) { Say "Ye workbook abhi kisi file me save nahi hai, badlav sirf Excel me khule hue hain." }
  }
} catch {
  $msg = $_.Exception.Message
  if ($msg -match '800AC472') { $msg = "Excel abhi vyast hai (koi cell edit ho raha hai ya dialog khula hai). Enter/Esc dabake dobara bolo." }
  Say ("Excel se baat nahi ho payi: " + $msg)
}
Finish
'''

USAGE = (
    "Excel Live Edit: khuli hui Excel workbook me badlav. stdin me JSON do, jaise "
    '{"ops":[{"op":"add_column","header":"Rating","values":[4.5,3.9],"before":"Status"}]}. '
    "Ops: info, add_column, move_column, delete_column, rename_column, clear_where, set_where, set_cells, add_row, sort."
)


def main() -> None:
    if os.name != "nt":
        print("Ye skill sirf Windows pe, Microsoft Excel ke saath chalta hai.")
        return
    raw = sys.stdin.read().strip() if not sys.stdin.isatty() else ""
    if raw.startswith("﻿"):
        raw = raw[1:]
    if not raw:
        job = {"ops": [{"op": "info"}]}
    else:
        # A Windows path is often written with single backslashes ("C:\Users\me\a.xlsx"), which is not JSON
        # ("\U") or, worse, is ("\t" = a tab). In the "file" value every backslash is a path separator.
        raw = re.sub(r'("file"\s*:\s*")((?:[^"\\]|\\.)*)(")',
                     lambda m: m.group(1) + m.group(2).replace("\\\\", "\\").replace("\\", "\\\\") + m.group(3), raw, count=1)
        try:
            job = json.loads(raw)
        except ValueError:
            print("stdin JSON nahi tha, kuch nahi badla. " + USAGE)
            return
        if isinstance(job, list):
            job = {"ops": job}
        if not isinstance(job, dict):
            print("stdin JSON object hona chahiye. " + USAGE)
            return
        if "ops" not in job and "op" in job:
            job = {"ops": [job]}
    tmp = tempfile.mkdtemp(prefix="maya_xl_")
    job_path = os.path.join(tmp, "job.json")
    ps_path = os.path.join(tmp, "live.ps1.txt")
    try:
        with open(job_path, "w", encoding="utf-8") as f:
            json.dump(job, f, ensure_ascii=False)
        with open(ps_path, "w", encoding="utf-8") as f:
            f.write(PS_SCRIPT)
        env = dict(os.environ, MAYA_XL_JOB=job_path, MAYA_XL_PS=ps_path)
        # the script text is read and run as one block: nothing is installed and no policy is changed
        boot = "& ([scriptblock]::Create([IO.File]::ReadAllText($env:MAYA_XL_PS, [Text.Encoding]::UTF8)))"
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", boot],
            capture_output=True, timeout=13, env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        text = proc.stdout.decode("utf-8", "replace").strip()
        if text:
            print(text)
        else:
            err = proc.stderr.decode("utf-8", "replace").strip().splitlines()
            print("Excel se jawab nahi aaya, kuch badla ya nahi ye pakka nahi." + (" (" + err[0][:160] + ")" if err else ""))
    except subprocess.TimeoutExpired:
        print("Excel ne 13 second me jawab nahi diya (shayad koi dialog khula hai). Kaam poora hua ya nahi, sheet dekh ke pakka karo.")
    except FileNotFoundError:
        print("Windows PowerShell nahi mila, ye skill uske bina nahi chal sakta.")
    except Exception as e:  # never raise to the top
        print("Excel Live Edit nahi chal paya: %s" % e)
    finally:
        for p in (job_path, ps_path):
            try:
                os.remove(p)
            except OSError:
                pass
        try:
            os.rmdir(tmp)
        except OSError:
            pass


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    main()

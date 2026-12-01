import React from 'react';

const ATTENDANCE_HEADERS = ['Exam date', 'Subject code', 'Total', 'Present', 'Absent', 'Attendance rate'];
const ATTENDANCE_SUBJECT = /^(\d{4}[-–]\d{2}[-–]\d{2})\s*\|\s*Subject(?: code)?:\s*([^\s:|]+)\s*:?\s*(.*)$/i;
const ATTENDANCE_COUNTS = /^Total:\s*([\d,]+)\s*[,|]\s*Present:\s*([\d,]+)\s*[,|]\s*Absent:\s*([\d,]+)\s*\(([\d.]+%)\)$/i;
const ABSENTEE_HEADERS = ['Student', 'USN', 'Branch', 'Subject code', 'Exam date'];
const ABSENTEE_ROW = /^(.+?)\s*\(\s*USN:\s*([^\s,)]+)\s*\)\s*,\s*Branch:\s*([^,]+?)\s*,\s*Subject(?: code)?:\s*([^,]+?)\s*,\s*(?:Exam )?Date:\s*(\d{4}[-–]\d{2}[-–]\d{2})\.?$/i;

function renderEmphasis(text) {
  return text.split(/(\*{2,3}[^*]+\*{2,3}|__[^_]+__)/g).map((part, index) => (
    index % 2 === 0 ? part.replaceAll('*', '') : (
      <strong key={index} className="font-semibold">{part.replace(/^(\*+|__)|(\*+|__)$/g, '')}</strong>
    )
  ));
}

function tableCells(line) {
  const text = line.trim().replace(/^\||(?<!\\)\|$/g, '');
  return text.split(/(?<!\\)\|/).map((cell) => cell.trim().replaceAll('\\|', '|'));
}

function markdownTable(lines, index) {
  if (!lines[index].includes('|') || !lines[index + 1]?.includes('|')) return null;
  const headers = tableCells(lines[index]);
  const separators = tableCells(lines[index + 1]);
  if (headers.length < 2 || headers.length !== separators.length ||
      !separators.every((separator) => /^:?-{3,}:?$/.test(separator))) return null;

  const rows = [];
  let end = index + 2;
  while (lines[end]?.includes('|')) {
    const row = tableCells(lines[end]);
    if (row.length !== headers.length) break;
    rows.push(row);
    end++;
  }
  return rows.length ? { type: 'table', headers, rows, end } : null;
}

function attendanceLine(line) {
  return (line || '').trim().replace(/^(?:[*+-]|\d+[.)])\s+/, '').replaceAll('*', '');
}

function attendanceTable(lines, index) {
  const rows = [];
  let end = index;
  while (end < lines.length) {
    const subject = attendanceLine(lines[end]).match(ATTENDANCE_SUBJECT);
    if (!subject) break;
    const totals = subject[3] || attendanceLine(lines[end + 1]);
    const counts = totals.match(ATTENDANCE_COUNTS);
    if (!counts) break;
    rows.push([subject[1], subject[2], ...counts.slice(1)]);
    end += subject[3] ? 1 : 2;
  }
  return rows.length ? { type: 'table', headers: ATTENDANCE_HEADERS, rows, end } : null;
}

function absenteeTable(lines, index) {
  const rows = [];
  let end = index;
  while (end < lines.length) {
    const match = attendanceLine(lines[end]).match(ABSENTEE_ROW);
    if (!match) break;
    rows.push(match.slice(1));
    end++;
  }
  return rows.length ? { type: 'table', headers: ABSENTEE_HEADERS, rows, end } : null;
}

function messageBlocks(content) {
  const blocks = [];
  let list = null;
  const lines = content.split(/\r?\n/);
  for (let index = 0; index < lines.length; index++) {
    const table = markdownTable(lines, index) || attendanceTable(lines, index) || absenteeTable(lines, index);
    if (table) {
      blocks.push(table);
      list = null;
      index = table.end - 1;
      continue;
    }
    const text = lines[index].trim();
    const item = text.match(/^([*+-]|\d+[.)])\s+(.+)$/);
    if (item) {
      const type = /^\d/.test(item[1]) ? 'ol' : 'ul';
      if (list?.type !== type) {
        list = { type, items: [], start: type === 'ol' ? parseInt(item[1], 10) : undefined };
        blocks.push(list);
      }
      list.items.push(item[2]);
    } else {
      list = null;
      if (!text) continue;
      const heading = text.match(/^#{1,6}\s+(.+)$/);
      blocks.push(heading ? { type: 'heading', text: heading[1] } : { type: 'paragraph', text });
    }
  }
  return blocks;
}

function MessageTable({ headers, rows }) {
  const numeric = headers.map((header) => /^(total|present|absent|unclear|attendance (rate|%)|percentage)$/i.test(header));
  return (
    <div
      role="region"
      aria-label="Chat results table"
      tabIndex={0}
      className="max-w-full overflow-x-auto rounded-lg border border-[#E5E7EB] focus-visible:outline focus-visible:outline-2 focus-visible:outline-[#293F2D]"
    >
      <table className="w-full min-w-max whitespace-nowrap">
        <thead className="bg-[#EDF3ED] text-[#293F2D]">
          <tr>
            {headers.map((header, index) => (
              <th key={index} scope="col" className={`px-3 py-2 font-semibold ${numeric[index] ? 'text-right' : 'text-left'}`}>
                {renderEmphasis(header)}
              </th>
            ))}
          </tr>
        </thead>
        <tbody className="divide-y divide-[#E5E7EB]">
          {rows.map((row, index) => (
            <tr key={index} className="even:bg-[#FAF9F6]">
              {row.map((cell, cellIndex) => (
                <td key={cellIndex} className={`px-3 py-2 ${numeric[cellIndex] ? 'text-right tabular-nums' : 'text-left'}`}>
                  {renderEmphasis(cell)}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export default function AssistantMessage({ content }) {
  return (
    <div className="space-y-1.5">
      {messageBlocks(content).map((block, index) => {
        if (block.type === 'table') {
          return <MessageTable key={index} headers={block.headers} rows={block.rows} />;
        }
        if (block.items) {
          const List = block.type;
          return (
            <List key={index} start={block.start} className={`space-y-1 pl-5 ${block.type === 'ol' ? 'list-decimal' : 'list-disc'}`}>
              {block.items.map((item, itemIndex) => <li key={itemIndex}>{renderEmphasis(item)}</li>)}
            </List>
          );
        }
        return <p key={index} className={block.type === 'heading' ? 'font-semibold' : undefined}>{renderEmphasis(block.text)}</p>;
      })}
    </div>
  );
}

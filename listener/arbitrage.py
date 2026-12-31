"""Arbitrage board: the same company traded at home and in New York.

The goal is sentiment, not trading: how much more (or less) US investors pay for a share than investors in its home
market. No AI. Prices come from a Google Sheet of GOOGLEFINANCE formulas, published read-only: one request a scan.

Output: out/arb.enc, encrypted with the site key, read by the "ארביטראז'" tab.
"""
from __future__ import annotations

import json
import time
import csv
import io
import os
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from pathlib import Path

import requests

# id, Hebrew name, country, group, sector, US Google ticker, home Google ticker, ADR ratio (home shares per US share),
# overlap with NY hours. Ratios were checked against live prices (Dec 2026). "OTCMKTS:" = thin over-the-counter trading.
# Only companies above about $5B. Tokyo, Oslo, Santiago and Bogota are missing: GOOGLEFINANCE returns nothing for them.
PAIRS = [
    ("TEVA", "טבע", "ישראל", "il", "פארמה", "TEVA", "TLV:TEVA", 1, True),
    ("ESLT", "אלביט מערכות", "ישראל", "il", "ביטחון", "ESLT", "TLV:ESLT", 1, True),
    ("NICE", "נייס", "ישראל", "il", "תוכנה", "NICE", "TLV:NICE", 1, True),
    ("ICL", "כיל", "ישראל", "il", "כימיקלים", "ICL", "TLV:ICL", 1, True),
    ("TSEM", "טאואר", "ישראל", "il", "שבבים", "TSEM", "TLV:TSEM", 1, True),
    ("NVMI", "נובה", "ישראל", "il", "שבבים", "NVMI", "TLV:NVMI", 1, True),
    ("ORA", "אורמת", "ישראל", "il", "אנרגיה", "ORA", "TLV:ORA", 1, True),
    ("ENLT", "אנלייט", "ישראל", "il", "אנרגיה", "ENLT", "TLV:ENLT", 1, True),
    ("TSM", "TSMC", "טייוואן", "asia", "שבבים", "TSM", "TPE:2330", 5, False),
    ("UMC", "UMC", "טייוואן", "asia", "שבבים", "UMC", "TPE:2303", 5, False),
    ("ASX", "ASE", "טייוואן", "asia", "שבבים", "ASX", "TPE:3711", 2, False),
    ("CHT", "צ'ונגהווה טלקום", "טייוואן", "asia", "תקשורת", "CHT", "TPE:2412", 10, False),
    ("KB", "KB פיננסית", "קוריאה", "asia", "בנקים", "KB", "KRX:105560", 1, False),
    ("SHG", "שינהאן", "קוריאה", "asia", "בנקים", "SHG", "KRX:055550", 1, False),
    ("PKX", "POSCO", "קוריאה", "asia", "פלדה", "PKX", "KRX:005490", 0.25, False),
    ("KEP", "KEPCO", "קוריאה", "asia", "חשמל", "KEP", "KRX:015760", 0.5, False),
    ("WF", "ווּרי פיננסית", "קוריאה", "asia", "בנקים", "WF", "KRX:316140", 3, False),
    ("BABA", "עליבאבא", "סין", "asia", "אינטרנט", "BABA", "HKG:9988", 8, False),
    ("JD", "JD.com", "סין", "asia", "אינטרנט", "JD", "HKG:9618", 2, False),
    ("BIDU", "באידו", "סין", "asia", "אינטרנט", "BIDU", "HKG:9888", 8, False),
    ("NTES", "NetEase", "סין", "asia", "גיימינג", "NTES", "HKG:9999", 5, False),
    ("TCOM", "Trip.com", "סין", "asia", "תיירות", "TCOM", "HKG:9961", 1, False),
    ("LI", "Li Auto", "סין", "asia", "רכב", "LI", "HKG:2015", 2, False),
    ("NIO", "NIO", "סין", "asia", "רכב", "NIO", "HKG:9866", 1, False),
    ("XPEV", "XPeng", "סין", "asia", "רכב", "XPEV", "HKG:9868", 2, False),
    ("ZTO", "ZTO", "סין", "asia", "לוגיסטיקה", "ZTO", "HKG:2057", 1, False),
    ("BEKE", "KE Holdings", "סין", "asia", "נדל\"ן", "BEKE", "HKG:2423", 3, False),
    ("YUMC", "Yum China", "סין", "asia", "מסעדנות", "YUMC", "HKG:9987", 1, False),
    ("TME", "Tencent Music", "סין", "asia", "מדיה", "TME", "HKG:1698", 2, False),
    ("HTHT", "H World", "סין", "asia", "תיירות", "HTHT", "HKG:1179", 10, False),
    ("INFY", "אינפוסיס", "הודו", "asia", "תוכנה", "INFY", "NSE:INFY", 1, False),
    ("HDB", "HDFC בנק", "הודו", "asia", "בנקים", "HDB", "NSE:HDFCBANK", 3, False),
    ("IBN", "ICICI בנק", "הודו", "asia", "בנקים", "IBN", "NSE:ICICIBANK", 2, False),
    ("WIT", "ויפרו", "הודו", "asia", "תוכנה", "WIT", "NSE:WIPRO", 1, False),
    ("RDY", "ד\"ר רדיז", "הודו", "asia", "פארמה", "RDY", "NSE:DRREDDY", 1, False),
    ("BHP", "BHP", "אוסטרליה", "asia", "כרייה", "BHP", "ASX:BHP", 2, False),
    ("WDS", "וודסייד", "אוסטרליה", "asia", "אנרגיה", "WDS", "ASX:WDS", 1, False),
    ("ASML", "ASML", "הולנד", "europe", "שבבים", "ASML", "AMS:ASML", 1, True),
    ("ING", "ING", "הולנד", "europe", "בנקים", "ING", "AMS:INGA", 1, True),
    ("PHG", "פיליפס", "הולנד", "europe", "ציוד רפואי", "PHG", "AMS:PHIA", 1, True),
    ("SAP", "SAP", "גרמניה", "europe", "תוכנה", "SAP", "ETR:SAP", 1, True),
    ("DB", "דויטשה בנק", "גרמניה", "europe", "בנקים", "DB", "ETR:DBK", 1, True),
    ("FMS", "פרזניוס מדיקל", "גרמניה", "europe", "בריאות", "FMS", "ETR:FME", 0.5, True),
    ("TTE", "טוטאל", "צרפת", "europe", "אנרגיה", "TTE", "EPA:TTE", 1, True),
    ("SNY", "סאנופי", "צרפת", "europe", "פארמה", "SNY", "EPA:SAN", 0.5, True),
    ("NVS", "נוברטיס", "שווייץ", "europe", "פארמה", "NVS", "SWX:NOVN", 1, True),
    ("UBS", "UBS", "שווייץ", "europe", "בנקים", "UBS", "SWX:UBSG", 1, True),
    ("ALC", "אלקון", "שווייץ", "europe", "ציוד רפואי", "ALC", "SWX:ALC", 1, True),
    ("LOGI", "לוג'יטק", "שווייץ", "europe", "חומרה", "LOGI", "SWX:LOGN", 1, True),
    ("NVO", "נובו נורדיסק", "דנמרק", "europe", "פארמה", "NVO", "CPH:NOVO-B", 1, True),
    ("GMAB", "ג'נמאב", "דנמרק", "europe", "ביוטק", "GMAB", "CPH:GMAB", 0.1, True),
    ("ERIC", "אריקסון", "שוודיה", "europe", "תקשורת", "ERIC", "STO:ERIC-B", 1, True),
    ("NOK", "נוקיה", "פינלנד", "europe", "תקשורת", "NOK", "HEL:NOKIA", 1, True),
    ("SAN", "סנטנדר", "ספרד", "europe", "בנקים", "SAN", "BME:SAN", 1, True),
    ("BBVA", "BBVA", "ספרד", "europe", "בנקים", "BBVA", "BME:BBVA", 1, True),
    ("E", "אני (ENI)", "איטליה", "europe", "אנרגיה", "E", "BIT:ENI", 2, True),
    ("RACE", "פרארי", "איטליה", "europe", "רכב", "RACE", "BIT:RACE", 1, True),
    ("STLA", "סטלנטיס", "איטליה", "europe", "רכב", "STLA", "BIT:STLAM", 1, True),
    ("TS", "טנריס", "איטליה", "europe", "פלדה", "TS", "BIT:TEN", 2, True),
    ("BUD", "AB InBev", "בלגיה", "europe", "משקאות", "BUD", "EBR:ABI", 1, True),
    ("AZN", "אסטרזניקה", "בריטניה", "europe", "פארמה", "AZN", "LON:AZN", 1, True),
    ("SHEL", "של", "בריטניה", "europe", "אנרגיה", "SHEL", "LON:SHEL", 2, True),
    ("BP", "BP", "בריטניה", "europe", "אנרגיה", "BP", "LON:BP", 6, True),
    ("HSBC", "HSBC", "בריטניה", "europe", "בנקים", "HSBC", "LON:HSBA", 5, True),
    ("UL", "יוניליוור", "בריטניה", "europe", "צריכה", "UL", "LON:ULVR", 1, True),
    ("GSK", "GSK", "בריטניה", "europe", "פארמה", "GSK", "LON:GSK", 2, True),
    ("RIO", "ריו טינטו", "בריטניה", "europe", "כרייה", "RIO", "LON:RIO", 1, True),
    ("BTI", "בריטיש אמריקן טובקו", "בריטניה", "europe", "טבק", "BTI", "LON:BATS", 1, True),
    ("DEO", "דיאג'יו", "בריטניה", "europe", "משקאות", "DEO", "LON:DGE", 4, True),
    ("NGG", "נשיונל גריד", "בריטניה", "europe", "חשמל", "NGG", "LON:NG", 5, True),
    ("LYG", "לוידס", "בריטניה", "europe", "בנקים", "LYG", "LON:LLOY", 4, True),
    ("BCS", "ברקליס", "בריטניה", "europe", "בנקים", "BCS", "LON:BARC", 4, True),
    ("NWG", "נאטווסט", "בריטניה", "europe", "בנקים", "NWG", "LON:NWG", 2, True),
    ("RELX", "RELX", "בריטניה", "europe", "מידע", "RELX", "LON:REL", 1, True),
    ("VOD", "וודפון", "בריטניה", "europe", "תקשורת", "VOD", "LON:VOD", 10, True),
    ("IHG", "IHG", "בריטניה", "europe", "תיירות", "IHG", "LON:IHG", 1, True),
    ("RTO", "רנטוקיל", "בריטניה", "europe", "שירותים", "RTO", "LON:RTO", 5, True),
    ("VALE", "וואלה", "ברזיל", "latam", "כרייה", "VALE", "BVMF:VALE3", 1, True),
    ("PBR", "פטרובראס", "ברזיל", "latam", "אנרגיה", "PBR", "BVMF:PETR3", 2, True),
    ("ITUB", "איטאו", "ברזיל", "latam", "בנקים", "ITUB", "BVMF:ITUB4", 1, True),
    ("BBD", "בראדסקו", "ברזיל", "latam", "בנקים", "BBD", "BVMF:BBDC4", 1, True),
    ("ABEV", "אמבב", "ברזיל", "latam", "משקאות", "ABEV", "BVMF:ABEV3", 1, True),
    ("SBS", "סבספ", "ברזיל", "latam", "מים", "SBS", "BVMF:SBSP3", 1, True),
    ("SUZ", "סוזאנו", "ברזיל", "latam", "נייר", "SUZ", "BVMF:SUZB3", 1, True),
    ("GGB", "גרדאו", "ברזיל", "latam", "פלדה", "GGB", "BVMF:GGBR4", 1, True),
    ("AMX", "אמריקה מוביל", "מקסיקו", "latam", "תקשורת", "AMX", "BMV:AMXB", 20, True),
    ("FMX", "FEMSA", "מקסיקו", "latam", "צריכה", "FMX", "BMV:FEMSAUBD", 10, True),
    ("CX", "סמקס", "מקסיקו", "latam", "בנייה", "CX", "BMV:CEMEXCPO", 10, True),
    ("ASR", "ASUR", "מקסיקו", "latam", "תעופה", "ASR", "BMV:ASURB", 10, True),
    ("PAC", "GAP", "מקסיקו", "latam", "תעופה", "PAC", "BMV:GAPB", 10, True),
    ("GFI", "גולד פילדס", "דרום אפריקה", "latam", "כרייה", "GFI", "JSE:GFI", 1, True),
    ("SBSW", "סיבניי-סטילווטר", "דרום אפריקה", "latam", "כרייה", "SBSW", "JSE:SSW", 4, True),
    ("HMY", "הרמוני גולד", "דרום אפריקה", "latam", "כרייה", "HMY", "JSE:HAR", 1, True),
    ("RY", "רויאל בנק", "קנדה", "canada", "בנקים", "RY", "TSE:RY", 1, True),
    ("TD", "TD", "קנדה", "canada", "בנקים", "TD", "TSE:TD", 1, True),
    ("BNS", "סקוטיהבנק", "קנדה", "canada", "בנקים", "BNS", "TSE:BNS", 1, True),
    ("BMO", "BMO", "קנדה", "canada", "בנקים", "BMO", "TSE:BMO", 1, True),
    ("CM", "CIBC", "קנדה", "canada", "בנקים", "CM", "TSE:CM", 1, True),
    ("SHOP", "שופיפיי", "קנדה", "canada", "תוכנה", "SHOP", "TSE:SHOP", 1, True),
    ("ENB", "אנברידג'", "קנדה", "canada", "אנרגיה", "ENB", "TSE:ENB", 1, True),
    ("CNQ", "קנדיאן נאצ'רל", "קנדה", "canada", "אנרגיה", "CNQ", "TSE:CNQ", 1, True),
    ("SU", "סאנקור", "קנדה", "canada", "אנרגיה", "SU", "TSE:SU", 1, True),
    ("CVE", "סנובוס", "קנדה", "canada", "אנרגיה", "CVE", "TSE:CVE", 1, True),
    ("TRP", "TC אנרג'י", "קנדה", "canada", "אנרגיה", "TRP", "TSE:TRP", 1, True),
    ("IMO", "אימפריאל אויל", "קנדה", "canada", "אנרגיה", "IMO", "TSE:IMO", 1, True),
    ("CP", "קנדיאן פסיפיק", "קנדה", "canada", "רכבות", "CP", "TSE:CP", 1, True),
    ("CNI", "קנדיאן נשיונל", "קנדה", "canada", "רכבות", "CNI", "TSE:CNR", 1, True),
    ("TRI", "תומסון רויטרס", "קנדה", "canada", "מידע", "TRI", "TSE:TRI", 1, True),
    ("BN", "ברוקפילד", "קנדה", "canada", "השקעות", "BN", "TSE:BN", 1, True),
    ("BAM", "ברוקפילד AM", "קנדה", "canada", "השקעות", "BAM", "TSE:BAM", 1, True),
    ("MFC", "מניולייף", "קנדה", "canada", "ביטוח", "MFC", "TSE:MFC", 1, True),
    ("SLF", "סאן לייף", "קנדה", "canada", "ביטוח", "SLF", "TSE:SLF", 1, True),
    ("NTR", "נוטריין", "קנדה", "canada", "כימיקלים", "NTR", "TSE:NTR", 1, True),
    ("CCJ", "קאמקו", "קנדה", "canada", "אורניום", "CCJ", "TSE:CCO", 1, True),
    ("AEM", "אגניקו איגל", "קנדה", "canada", "זהב", "AEM", "TSE:AEM", 1, True),
    ("WPM", "ויטון", "קנדה", "canada", "זהב", "WPM", "TSE:WPM", 1, True),
    ("FNV", "פרנקו-נבאדה", "קנדה", "canada", "זהב", "FNV", "TSE:FNV", 1, True),
    ("B", "בריק", "קנדה", "canada", "זהב", "B", "TSE:ABX", 1, True),
    ("TECK", "טק", "קנדה", "canada", "כרייה", "TECK", "TSE:TECK.B", 1, True),
    ("GIB", "CGI", "קנדה", "canada", "תוכנה", "GIB", "TSE:GIB.A", 1, True),
    ("QSR", "רסטורנט ברנדס", "קנדה", "canada", "מסעדנות", "QSR", "TSE:QSR", 1, True),
    ("WCN", "ווייסט קונקשנס", "קנדה", "canada", "שירותים", "WCN", "TSE:WCN", 1, True),
    ("BCE", "BCE", "קנדה", "canada", "תקשורת", "BCE", "TSE:BCE", 1, True),
    ("TU", "טלוס", "קנדה", "canada", "תקשורת", "TU", "TSE:T", 1, True),
    ("FTS", "פורטיס", "קנדה", "canada", "חשמל", "FTS", "TSE:FTS", 1, True),
    ("MGA", "מגנה", "קנדה", "canada", "רכב", "MGA", "TSE:MG", 1, True),
    ("SSNLF", "סמסונג", "קוריאה", "asia", "אלקטרוניקה", "OTCMKTS:SSNLF", "KRX:005930", 1, False),
    ("TCEHY", "טנסנט", "סין", "asia", "אינטרנט", "OTCMKTS:TCEHY", "HKG:0700", 1, False),
    ("MPNGY", "מייטואן", "סין", "asia", "אינטרנט", "OTCMKTS:MPNGY", "HKG:3690", 2, False),
    ("XIACY", "שיאומי", "סין", "asia", "אלקטרוניקה", "OTCMKTS:XIACY", "HKG:1810", 5, False),
    ("BYDDY", "BYD", "סין", "asia", "רכב", "OTCMKTS:BYDDY", "HKG:1211", 1, False),
    ("PNGAY", "פינג אן", "סין", "asia", "ביטוח", "OTCMKTS:PNGAY", "HKG:2318", 2, False),
    ("AAGIY", "AIA", "הונג קונג", "asia", "ביטוח", "OTCMKTS:AAGIY", "HKG:1299", 4, False),
    ("IDCBY", "ICBC", "סין", "asia", "בנקים", "OTCMKTS:IDCBY", "HKG:1398", 20, False),
    ("CSLLY", "CSL", "אוסטרליה", "asia", "ביוטק", "OTCMKTS:CSLLY", "ASX:CSL", 0.25, False),
    ("NSRGY", "נסטלה", "שווייץ", "europe", "מזון", "OTCMKTS:NSRGY", "SWX:NESN", 1, True),
    ("RHHBY", "רוש", "שווייץ", "europe", "פארמה", "OTCMKTS:RHHBY", "SWX:RO", 0.125, True),
    ("ZURVY", "ציריך ביטוח", "שווייץ", "europe", "ביטוח", "OTCMKTS:ZURVY", "SWX:ZURN", 0.05, True),
    ("CFRUY", "ריש'מון", "שווייץ", "europe", "יוקרה", "OTCMKTS:CFRUY", "SWX:CFR", 0.1, True),
    ("HCMLY", "הולסים", "שווייץ", "europe", "בנייה", "OTCMKTS:HCMLY", "SWX:HOLN", 0.2, True),
    ("LVMUY", "LVMH", "צרפת", "europe", "יוקרה", "OTCMKTS:LVMUY", "EPA:MC", 0.2, True),
    ("HESAY", "הרמס", "צרפת", "europe", "יוקרה", "OTCMKTS:HESAY", "EPA:RMS", 0.02, True),
    ("LRLCY", "לוריאל", "צרפת", "europe", "צריכה", "OTCMKTS:LRLCY", "EPA:OR", 0.2, True),
    ("EADSY", "איירבוס", "צרפת", "europe", "תעופה", "OTCMKTS:EADSY", "EPA:AIR", 0.25, True),
    ("SBGSY", "שניידר", "צרפת", "europe", "תעשייה", "OTCMKTS:SBGSY", "EPA:SU", 0.2, True),
    ("AXAHY", "AXA", "צרפת", "europe", "ביטוח", "OTCMKTS:AXAHY", "EPA:CS", 1, True),
    ("BNPQY", "BNP", "צרפת", "europe", "בנקים", "OTCMKTS:BNPQY", "EPA:BNP", 0.5, True),
    ("SAFRY", "ספרן", "צרפת", "europe", "תעופה", "OTCMKTS:SAFRY", "EPA:SAF", 0.25, True),
    ("ESLOY", "אסילור לוקסוטיקה", "צרפת", "europe", "צריכה", "OTCMKTS:ESLOY", "EPA:EL", 0.5, True),
    ("AIQUY", "אייר ליקיד", "צרפת", "europe", "כימיקלים", "OTCMKTS:AIQUY", "EPA:AI", 0.2, True),
    ("SIEGY", "סימנס", "גרמניה", "europe", "תעשייה", "OTCMKTS:SIEGY", "ETR:SIE", 0.5, True),
    ("ALIZY", "אליאנץ", "גרמניה", "europe", "ביטוח", "OTCMKTS:ALIZY", "ETR:ALV", 0.1, True),
    ("DTEGY", "דויטשה טלקום", "גרמניה", "europe", "תקשורת", "OTCMKTS:DTEGY", "ETR:DTE", 1, True),
    ("MBGYY", "מרצדס", "גרמניה", "europe", "רכב", "OTCMKTS:MBGYY", "ETR:MBG", 0.25, True),
    ("BMWKY", "BMW", "גרמניה", "europe", "רכב", "OTCMKTS:BMWKY", "ETR:BMW", 0.333, True),
    ("VWAGY", "פולקסווגן", "גרמניה", "europe", "רכב", "OTCMKTS:VWAGY", "ETR:VOW3", 0.1, True),
    ("BASFY", "BASF", "גרמניה", "europe", "כימיקלים", "OTCMKTS:BASFY", "ETR:BAS", 0.25, True),
    ("BAYRY", "באייר", "גרמניה", "europe", "פארמה", "OTCMKTS:BAYRY", "ETR:BAYN", 0.25, True),
    ("MURGY", "מינכן רה", "גרמניה", "europe", "ביטוח", "OTCMKTS:MURGY", "ETR:MUV2", 0.02, True),
    ("IFNNY", "אינפיניאון", "גרמניה", "europe", "שבבים", "OTCMKTS:IFNNY", "ETR:IFX", 1, True),
    ("PROSY", "פרוסוס", "הולנד", "europe", "אינטרנט", "OTCMKTS:PROSY", "AMS:PRX", 0.2, True),
    ("ADYEY", "אדיין", "הולנד", "europe", "תשלומים", "OTCMKTS:ADYEY", "AMS:ADYEN", 0.01, True),
    ("IBDRY", "איברדרולה", "ספרד", "europe", "חשמל", "OTCMKTS:IBDRY", "BME:IBE", 4, True),
    ("IDEXY", "אינדיטקס", "ספרד", "europe", "אופנה", "OTCMKTS:IDEXY", "BME:ITX", 0.25, True),
    ("ENLAY", "אנל", "איטליה", "europe", "חשמל", "OTCMKTS:ENLAY", "BIT:ENEL", 1, True),
    ("ISNPY", "אינטזה", "איטליה", "europe", "בנקים", "OTCMKTS:ISNPY", "BIT:ISP", 6, True),
    ("UNCRY", "יוניקרדיט", "איטליה", "europe", "בנקים", "OTCMKTS:UNCRY", "BIT:UCG", 0.5, True),
    ("ATLKY", "אטלס קופקו", "שוודיה", "europe", "תעשייה", "OTCMKTS:ATLKY", "STO:ATCO-A", 1, True),
    ("VLVLY", "וולוו", "שוודיה", "europe", "רכב", "OTCMKTS:VLVLY", "STO:VOLV-B", 1, True),
    ("DSDVY", "DSV", "דנמרק", "europe", "לוגיסטיקה", "OTCMKTS:DSDVY", "CPH:DSV", 0.5, True),
    ("GLNCY", "גלנקור", "בריטניה", "europe", "כרייה", "OTCMKTS:GLNCY", "LON:GLEN", 2, True),
    ("RYCEY", "רולס-רויס", "בריטניה", "europe", "תעופה", "OTCMKTS:RYCEY", "LON:RR", 1, True),
    ("BAESY", "BAE", "בריטניה", "europe", "ביטחון", "OTCMKTS:BAESY", "LON:BA", 4, True),
    ("TSCDY", "טסקו", "בריטניה", "europe", "קמעונאות", "OTCMKTS:TSCDY", "LON:TSCO", 3, True),
    ("CMPGY", "קומפס", "בריטניה", "europe", "שירותים", "OTCMKTS:CMPGY", "LON:CPG", 1, True),
    ("NGLOY", "אנגלו אמריקן", "בריטניה", "europe", "כרייה", "OTCMKTS:NGLOY", "LON:AAL", 0.5, True),
]
EN_NAMES = {"TEVA": "Teva", "ESLT": "Elbit Systems", "NICE": "NICE", "ICL": "ICL Group", "TSEM": "Tower Semiconductor", "NVMI": "Nova", "ORA": "Ormat", "ENLT": "Enlight", "TSM": "TSMC", "UMC": "UMC", "ASX": "ASE Technology", "CHT": "Chunghwa Telecom", "KB": "KB Financial", "SHG": "Shinhan Financial", "PKX": "POSCO", "KEP": "KEPCO", "WF": "Woori Financial", "BABA": "Alibaba", "JD": "JD.com", "BIDU": "Baidu", "NTES": "NetEase", "TCOM": "Trip.com", "LI": "Li Auto", "NIO": "NIO", "XPEV": "XPeng", "ZTO": "ZTO Express", "BEKE": "KE Holdings", "YUMC": "Yum China", "TME": "Tencent Music", "HTHT": "H World", "INFY": "Infosys", "HDB": "HDFC Bank", "IBN": "ICICI Bank", "WIT": "Wipro", "RDY": "Dr. Reddy's", "BHP": "BHP", "WDS": "Woodside", "ASML": "ASML", "ING": "ING", "PHG": "Philips", "SAP": "SAP", "DB": "Deutsche Bank", "FMS": "Fresenius Medical Care", "TTE": "TotalEnergies", "SNY": "Sanofi", "NVS": "Novartis", "UBS": "UBS", "ALC": "Alcon", "LOGI": "Logitech", "NVO": "Novo Nordisk", "GMAB": "Genmab", "ERIC": "Ericsson", "NOK": "Nokia", "SAN": "Banco Santander", "BBVA": "BBVA", "E": "Eni", "RACE": "Ferrari", "STLA": "Stellantis", "TS": "Tenaris", "BUD": "AB InBev", "AZN": "AstraZeneca", "SHEL": "Shell", "BP": "BP", "HSBC": "HSBC", "UL": "Unilever", "GSK": "GSK", "RIO": "Rio Tinto", "BTI": "British American Tobacco", "DEO": "Diageo", "NGG": "National Grid", "LYG": "Lloyds", "BCS": "Barclays", "NWG": "NatWest", "RELX": "RELX", "VOD": "Vodafone", "IHG": "IHG Hotels", "RTO": "Rentokil", "VALE": "Vale", "PBR": "Petrobras", "ITUB": "Itaú Unibanco", "BBD": "Bradesco", "ABEV": "Ambev", "SBS": "Sabesp", "SUZ": "Suzano", "GGB": "Gerdau", "AMX": "América Móvil", "FMX": "FEMSA", "CX": "Cemex", "ASR": "ASUR", "PAC": "GAP Airports", "GFI": "Gold Fields", "SBSW": "Sibanye-Stillwater", "HMY": "Harmony Gold", "RY": "Royal Bank of Canada", "TD": "TD Bank", "BNS": "Scotiabank", "BMO": "BMO", "CM": "CIBC", "SHOP": "Shopify", "ENB": "Enbridge", "CNQ": "Canadian Natural", "SU": "Suncor", "CVE": "Cenovus", "TRP": "TC Energy", "IMO": "Imperial Oil", "CP": "CPKC", "CNI": "CN Rail", "TRI": "Thomson Reuters", "BN": "Brookfield", "BAM": "Brookfield AM", "MFC": "Manulife", "SLF": "Sun Life", "NTR": "Nutrien", "CCJ": "Cameco", "AEM": "Agnico Eagle", "WPM": "Wheaton Precious Metals", "FNV": "Franco-Nevada", "B": "Barrick", "TECK": "Teck", "GIB": "CGI", "QSR": "Restaurant Brands", "WCN": "Waste Connections", "BCE": "BCE", "TU": "Telus", "FTS": "Fortis", "MGA": "Magna", "SSNLF": "Samsung Electronics", "TCEHY": "Tencent", "MPNGY": "Meituan", "XIACY": "Xiaomi", "BYDDY": "BYD", "PNGAY": "Ping An", "AAGIY": "AIA", "IDCBY": "ICBC", "CSLLY": "CSL", "NSRGY": "Nestlé", "RHHBY": "Roche", "ZURVY": "Zurich Insurance", "CFRUY": "Richemont", "HCMLY": "Holcim", "LVMUY": "LVMH", "HESAY": "Hermès", "LRLCY": "L'Oréal", "EADSY": "Airbus", "SBGSY": "Schneider Electric", "AXAHY": "AXA", "BNPQY": "BNP Paribas", "SAFRY": "Safran", "ESLOY": "EssilorLuxottica", "AIQUY": "Air Liquide", "SIEGY": "Siemens", "ALIZY": "Allianz", "DTEGY": "Deutsche Telekom", "MBGYY": "Mercedes-Benz", "BMWKY": "BMW", "VWAGY": "Volkswagen", "BASFY": "BASF", "BAYRY": "Bayer", "MURGY": "Munich Re", "IFNNY": "Infineon", "PROSY": "Prosus", "ADYEY": "Adyen", "IBDRY": "Iberdrola", "IDEXY": "Inditex", "ENLAY": "Enel", "ISNPY": "Intesa Sanpaolo", "UNCRY": "UniCredit", "ATLKY": "Atlas Copco", "VLVLY": "Volvo", "DSDVY": "DSV", "GLNCY": "Glencore", "RYCEY": "Rolls-Royce", "BAESY": "BAE Systems", "TSCDY": "Tesco", "CMPGY": "Compass Group", "NGLOY": "Anglo American"}
COUNTRY_EN = {"ישראל": "Israel", "טייוואן": "Taiwan", "קוריאה": "Korea", "סין": "China", "הונג קונג": "Hong Kong", "הודו": "India", "אוסטרליה": "Australia", "הולנד": "Netherlands", "גרמניה": "Germany", "צרפת": "France", "שווייץ": "Switzerland", "דנמרק": "Denmark", "שוודיה": "Sweden", "פינלנד": "Finland", "ספרד": "Spain", "איטליה": "Italy", "בלגיה": "Belgium", "בריטניה": "UK", "ברזיל": "Brazil", "מקסיקו": "Mexico", "דרום אפריקה": "South Africa", "קנדה": "Canada"}
GROUPS = {"il": "ישראל", "asia": "אסיה ואוסטרליה", "europe": "אירופה", "latam": "אמריקה הלטינית ואפריקה", "canada": "קנדה"}
SUBUNIT = {"ILA": ("ILS", 100), "GBp": ("GBP", 100), "GBX": ("GBP", 100), "ZAc": ("ZAR", 100), "ZAC": ("ZAR", 100)}
FX = ["ILS", "TWD", "KRW", "HKD", "INR", "AUD", "EUR", "CHF", "DKK", "SEK", "GBP", "BRL", "MXN", "ZAR", "CAD"]
# Prices come from a Google Sheet with GOOGLEFINANCE formulas, published read-only. One request per scan, no quota.
SHEET_ID = os.environ.get("ARB_SHEET_ID") or "16MjnlJOZPTQ76nIQVumI_CXLP3IpAtHGiyyOEma58yg"
SHEET_URL = "https://docs.google.com/spreadsheets/d/{id}/export?format=csv&gid=1001"  # the "prices" tab
# Second tab, "stats": symbol, marketcap, volumeavg, currency, shares (GOOGLEFINANCE). These move slowly, so the tab is
# read a few times a day and kept in arb.enc between scans.
STATS_URL = "https://docs.google.com/spreadsheets/d/{id}/export?format=csv&gid=1002"
STATS_HOURS = 6
# GOOGLEFINANCE "tradetime" is the exchange's own wall-clock time; these turn it into real UTC
EXCHANGE_TZ = {"": "America/New_York", "OTCMKTS": "America/New_York", "TLV": "Asia/Jerusalem", "TPE": "Asia/Taipei",
               "KRX": "Asia/Seoul", "HKG": "Asia/Hong_Kong", "NSE": "Asia/Kolkata", "ASX": "Australia/Sydney",
               "LON": "Europe/London", "HEL": "Europe/Helsinki", "BVMF": "America/Sao_Paulo", "BMV": "America/Mexico_City",
               "JSE": "Africa/Johannesburg", "TSE": "America/Toronto"}
STALE_DAYS = 4         # an over-the-counter quote this old is no price at all
RATIO_SUSPECT = 30.0   # a gap this large means a wrong ratio or bad data, never sentiment (TSMC alone runs 10-20%)
SYNC_MINUTES = 60      # both prices within this window -> a true like-for-like comparison
LIVE_MINUTES = 45      # Google's data is delayed up to ~20 minutes; a trade newer than this means the market is open
HISTORY_DAYS = 60


def _iso(ts: float | None) -> str | None:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat() if ts else None


def sheet_rows() -> list:
    """The sheet layout, also used to build it: symbol, Google ticker, then formulas for price, currency, trade time
    (Unix seconds, the sheet's time zone is UTC) and the previous close."""
    rows = []
    for sym in [s for pr in PAIRS for s in (pr[5], pr[6])]:
        rows.append([sym, sym])
    for c in FX:
        rows.append([f"{c}=X", f"CURRENCY:USD{c}"])
    out = [["symbol", "google", "price", "currency", "time", "prev"]]
    for n, (sym, g) in enumerate(rows, start=2):
        out.append([sym, g, f'=IFERROR(GOOGLEFINANCE(B{n}),"")' if g.startswith("CURRENCY:") else f'=IFERROR(GOOGLEFINANCE(B{n},"price"),"")',
                    f'=IFERROR(GOOGLEFINANCE(B{n},"currency"),"")' if not g.startswith("CURRENCY:") else "",
                    f'=IFERROR(ROUND((GOOGLEFINANCE(B{n},"tradetime")-DATE(1970,1,1))*86400),"")' if not g.startswith("CURRENCY:") else "",
                    f'=IFERROR(GOOGLEFINANCE(B{n},"closeyest"),"")' if not g.startswith("CURRENCY:") else ""])
    return out


def _to_utc(sym: str, wall: float) -> float:
    prefix = sym.split(":", 1)[0] if ":" in sym else ""
    zone = EXCHANGE_TZ.get(prefix, "Europe/Paris")  # AMS, ETR, EPA, BIT, EBR, BME, SWX, CPH, STO
    try:
        naive = datetime.fromtimestamp(wall, tz=timezone.utc).replace(tzinfo=None)
        return naive.replace(tzinfo=ZoneInfo(zone)).timestamp()
    except Exception:  # noqa: BLE001 - no time zone data: keep the raw value
        return wall


def _fetch_sheet() -> tuple:
    """{symbol: quote} from the published sheet, and a short status for the log."""
    if not SHEET_ID or SHEET_ID.startswith("__"):
        return {}, "no sheet"
    try:
        r = requests.get(SHEET_URL.format(id=SHEET_ID), timeout=20)
    except requests.RequestException as exc:
        return {}, type(exc).__name__
    if r.status_code != 200 or "text/csv" not in r.headers.get("Content-Type", ""):
        return {}, f"HTTP {r.status_code}"
    now, out = time.time(), {}
    for row in list(csv.reader(io.StringIO(r.content.decode("utf-8-sig"))))[1:]:
        row = (row + [""] * 6)[:6]
        sym, _g, price, cur, ts, prev = [x.strip() for x in row]
        try:
            price = float(price.replace(",", ""))
        except ValueError:
            continue
        if price <= 0:
            continue
        try:
            ts = _to_utc(sym, float(ts.replace(",", ""))) if ts else (now if sym.endswith("=X") else None)
        except ValueError:
            ts = None
        try:
            prev = float(prev.replace(",", "")) if prev else None
        except ValueError:
            prev = None
        out[sym] = {"price": price, "time": ts, "cur": cur or (sym[:-2] if sym.endswith("=X") else ""),
                    "prev": prev, "fetched": now}
    return out, f"{len(out)} prices"


def _num(x: str) -> float | None:
    try:
        v = float(x.replace(",", ""))
    except ValueError:
        return None
    return v if v > 0 else None


def _fetch_stats() -> tuple:
    """{symbol: {mcap, vol, shares}} from the "stats" tab, and a short status for the log."""
    if not SHEET_ID or SHEET_ID.startswith("__"):
        return {}, "no sheet"
    try:
        r = requests.get(STATS_URL.format(id=SHEET_ID), timeout=20)
    except requests.RequestException as exc:
        return {}, type(exc).__name__
    if r.status_code != 200 or "text/csv" not in r.headers.get("Content-Type", ""):
        return {}, f"HTTP {r.status_code}"
    rows = list(csv.reader(io.StringIO(r.content.decode("utf-8-sig"))))
    if not rows or [x.strip() for x in rows[0][:5]] != ["symbol", "marketcap", "volumeavg", "currency", "shares"]:
        return {}, "unexpected columns"
    out = {}
    for row in rows[1:]:
        sym, mcap, vol, _cur, shares = [x.strip() for x in (row + [""] * 5)[:5]]
        got = {k: v for k, v in (("mcap", _num(mcap)), ("vol", _num(vol)), ("shares", _num(shares))) if v}
        if sym and got:
            out[sym] = got
    return out, f"{len(out)} stats"


CAP_OUTDATED = {"XIACY"}  # Google's market cap here is far from shares times price (checked 31.12.2026)


def _market_cap(pid: str, us: dict, home: dict, us_price: float, home_usd: float, rate: float) -> float | None:
    """Company value in dollars. Google gives the market cap without saying in which currency: usually the home one, for
    some companies dollars. Shares times price tells which reading is right."""
    est = us["shares"] * us_price if us.get("shares") else (home["shares"] * home_usd if home.get("shares") else None)
    raw = home.get("mcap") or us.get("mcap")
    if not est:
        return None  # no way to tell the currency: better no number than a wrong one
    if raw and pid not in CAP_OUTDATED:
        options = (raw, raw / rate)
        best = min(options, key=lambda v: abs(v / est - 1))
        if abs(best / est - 1) <= 0.35:
            return best
        # several share classes (Petrobras, ICBC): the count covers one class, so the whole company is worth more
        larger = [v for v in options if est < v <= 6 * est]
        if larger:
            return min(larger)
    return est


def _local(c: dict) -> tuple:
    """(price in the main currency unit, currency)."""
    cur, div = SUBUNIT.get(c.get("cur", ""), (c.get("cur", ""), 1))
    return c["price"] / div, cur


def run(prev_dir: Path, out_dir: Path, key: bytes, encrypt, decrypt, log=print) -> dict:
    prev = {}
    p = prev_dir / "arb.enc"
    if p.exists():
        try:
            prev = json.loads(decrypt(key, json.loads(p.read_text())))
        except Exception:  # noqa: BLE001 - a broken old file only costs the history
            prev = {}
    cache, history = prev.get("cache", {}), prev.get("history", {})
    now_dt = datetime.now(timezone.utc)
    now = now_dt.timestamp()

    symbols = [s for pr in PAIRS for s in (pr[5], pr[6])] + [f"{c}=X" for c in FX]
    fresh, status = _fetch_sheet()
    cache.update(fresh)
    cache = {s: c for s, c in cache.items() if s in set(symbols)}
    fetched, failed = len(fresh), len(symbols) - len(fresh)

    stats, stats_at, stats_status = prev.get("stats") or {}, prev.get("stats_at") or 0, "kept"
    if now - stats_at > STATS_HOURS * 3600:
        new, stats_status = _fetch_stats()
        for sym, v in new.items():  # an empty cell keeps the last good value
            stats[sym] = {**stats.get(sym, {}), **v}
        if new:
            stats_at = now
    stats = {s: v for s, v in stats.items() if s in set(symbols)}

    def fx(cur: str) -> float | None:
        if cur == "USD":
            return 1.0
        c = cache.get(f"{cur}=X")
        return c["price"] if c and c.get("price") else None

    pairs, today = [], now_dt.strftime("%Y-%m-%d")
    for pid, he, country, group, sector, us_sym, home_sym, ratio, overlap in PAIRS:
        us, home = cache.get(us_sym), cache.get(home_sym)
        row = {"id": pid, "he": he, "en": EN_NAMES.get(pid, pid), "country": country, "country_en": COUNTRY_EN.get(country, country), "group": group, "sector": sector, "ratio": ratio, "overlap": overlap,
               "otc": us_sym.startswith("OTCMKTS:"), "us_sym": us_sym, "home_sym": home_sym}
        if not us or not home:
            row["warn"] = "אין נתונים"
            pairs.append(row)
            continue
        hp, hcur = _local(home)
        rate = fx(hcur)
        if not rate:
            row["warn"] = "אין שער מטבע"
            pairs.append(row)
            continue
        parity_usd = hp / rate * ratio
        gap = (us["price"] / parity_usd - 1) * 100
        live = lambda c: bool(c.get("time") and now - c["time"] <= LIVE_MINUTES * 60)  # noqa: E731
        synced = bool(us.get("time") and home.get("time") and abs(us["time"] - home["time"]) <= SYNC_MINUTES * 60)
        row.update(us_price=round(us["price"], 4), us_time=_iso(us.get("time")), us_live=live(us),
                   us_chg=round((us["price"] / us["prev"] - 1) * 100, 2) if us.get("prev") else None,
                   home_price=round(hp, 4), home_cur=hcur, home_time=_iso(home.get("time")), home_live=live(home),
                   home_chg=round((home["price"] / home["prev"] - 1) * 100, 2) if home.get("prev") else None,
                   parity_usd=round(parity_usd, 4), parity_local=round(us["price"] / ratio * rate, 4),
                   gap=round(gap, 2), synced=synced)
        us_st, home_st = stats.get(us_sym, {}), stats.get(home_sym, {})
        cap = _market_cap(pid, us_st, home_st, us["price"], hp / rate, rate)
        row.update(mcap=round(cap) if cap else None,  # all three in dollars; turnover = average daily volume x price
                   us_adv=round(us_st["vol"] * us["price"]) if us_st.get("vol") else None,
                   home_adv=round(home_st["vol"] * hp / rate) if home_st.get("vol") else None)
        oldest = min(us.get("time") or now, home.get("time") or now)
        if now - oldest > STALE_DAYS * 86400:
            row["warn"] = "המחיר לא התעדכן מאז " + datetime.fromtimestamp(oldest, tz=timezone.utc).strftime("%d.%m.%Y") + ": כמעט אין מסחר"
        elif abs(gap) > RATIO_SUSPECT:
            row["warn"] = "פער חריג: ייתכן יחס המרה שגוי"
        else:
            # one value a day: the last like-for-like reading, or for markets that never overlap, the latest one
            if synced or not overlap:
                history.setdefault(pid, {})[today] = round(gap, 2)
            # weekend readings only repeat Friday's gap, so they stay out of the stock's own normal
            before = [v for d, v in sorted(history.get(pid, {}).items()) if d < today and datetime.strptime(d, "%Y-%m-%d").weekday() < 5]
            past = before[-30:]
            if len(past) >= 5:
                avg = sum(past) / len(past)
                row.update(avg30=round(avg, 2), dev=round(gap - avg, 2), days=len(past))
            if before:
                row["yday"] = before[-1]
        pairs.append(row)

    cut = (now_dt - timedelta(days=HISTORY_DAYS)).strftime("%Y-%m-%d")
    history = {k: {d: v for d, v in h.items() if d >= cut} for k, h in history.items()}
    data = {"updated": now_dt.isoformat(), "pairs": pairs, "history": history, "cache": cache,
            "stats": stats, "stats_at": stats_at,
            "fx": {c: fx(c) for c in FX}, "fetch": {"ok": fetched, "missing": failed, "status": status}}
    if not any("gap" in r for r in pairs) and prev.get("pairs"):
        data["pairs"], data["stale"] = prev["pairs"], True  # nothing came back: keep showing the last good board
    (out_dir / "arb.enc").write_text(json.dumps(encrypt(key, json.dumps(data, ensure_ascii=False))))
    result = {"pairs": sum(1 for r in pairs if "gap" in r), "of": len(PAIRS), "sheet": status,
             "suspect": sum(1 for r in pairs if r.get("warn"))}
    log(f"arbitrage: {result['pairs']}/{result['of']} pairs, sheet: {status}, market cap and volume: {stats_status}")
    return result

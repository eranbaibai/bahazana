# בהאזנה

מעקב חי אחרי 45 מניות בממשק וואטסאפ: דיווחי SEC וחדשות, אחרי סינון AI שזורק רעש.
רץ כולו על GitHub (Actions סורק כל ~10 דקות, Pages מגיש את האתר), ונפתח מהטלפון.

כל התוכן באתר ובריפו **מוצפן** בסיסמה (AES-256-GCM). בלי הסיסמה רואים רק מסך כניסה.
הלוגים של הריצות מציגים מספרים בלבד, בלי כותרות.

## הגדרה חד-פעמית (אפשר מהטלפון, בדפדפן)

1. **סיסמה**: Settings → Secrets and variables → Actions → *New repository secret*
   - `DESK_PASSWORD` = הסיסמה של האתר
2. **מפתח AI חינמי** (מומלץ): https://aistudio.google.com/apikey → Create API key
   - secret בשם `AI_API_KEY`
3. **הפעלת סריקה ראשונה**: Actions → *listen* → *Run workflow*
4. **האתר**: Settings → Pages → Source: *Deploy from a branch* → `gh-pages` / root → Save
   - הכתובת תופיע שם: `https://<user>.github.io/<repo>/`
5. **בטלפון**: לפתוח את הכתובת → סיסמה → "הוסף למסך הבית". מופיע כאפליקציה בשם בהאזנה.

## הגדרות נוספות (Variables, לא חובה)

| שם | מה |
|---|---|
| `AI_MIN_SCORE` | 1-5, ברירת מחדל 3. ‏4 = רק ידיעות חשובות |
| `AI_MODEL` / `AI_BASE_URL` | ספק AI אחר עם API תואם OpenAI (למשל Groq: `https://api.groq.com/openai/v1`) |
| `SEC_USER_AGENT` | שם ואימייל (SEC מבקש) |
| `PAGES_CNAME` | דומיין משלך, למשל `desk.example.com` (וברשומת DNS: ‏CNAME ל-`<user>.github.io`) |

Secrets אופציונליים: `FINNHUB_API_KEY`, `ALERT_WEBHOOK_URL`.

## שימוש

- **סריקה עכשיו**: כפתור החץ המעגלי בדשבורד (פותח את GitHub → Run workflow).
- **מה סונן**: כפתור המשפך מציג באפור את מה שה-AI זרק.
- **יציאה**: כפתור היציאה מוחק את הסיסמה מהמכשיר.

## תוכן בסיס חדש מהאוטומציה

```
DESK_PASSWORD='...' python tools/build_site.py --dashboard export.html
```
מנקה מיתוג, מסיר סקירות ברוקרים, מצפין ל-`site/app.enc`. לעשות commit ל-`site/`.

## מבנה

- `listener/listen.py` – סריקה אחת: SEC + חדשות → סינון AI (קריאה אחת לכל סבב) → הצפנה
- `.github/workflows/listen.yml` – תזמון כל 10 דקות + פרסום ל-`gh-pages`
- `site/` – האתר הסטטי (index.html ללא נתונים, app.enc מוצפן)
- `tools/` – בניית האתר וניקוי הייצוא

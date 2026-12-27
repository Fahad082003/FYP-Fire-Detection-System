# Setup, Start aur Stop ki testing

Har command project folder ke PowerShell mein chalayein (aam window, Run as administrator nahi). Exit code dekhne ke liye command ke baad `$LASTEXITCODE` likhein: 0 = theek.

## A. Bilkul naya Windows 10/11 PC

Virtual machine (Hyper-V, VirtualBox) behtar hai: snapshot le lein taake test dobara ho sake. 15 GB khali jagah aur internet chahiye.

1. Project ki ZIP poori extract karein. ZIP mein `.env`, `.venv`, `run` aur `logs` **na** hon.
2. `powershell -ExecutionPolicy Bypass -File .\setup.ps1` chalayein aur Windows ki ijazat par **Yes** dabayein. Pehli dafa downloads ki wajah se der lagti hai; window band na karein.
3. Aakhir mein `Setup is complete and FireVision AI is running.` aana chahiye.
4. http://localhost:5291 kholein; `.env` ke `Seed__AdminEmail` aur `Seed__AdminPassword` se login karein.
5. `powershell -ExecutionPolicy Bypass -File .\stop.ps1`: `Sentinel stopped. Ports [5291, 8008] are free.`
6. `Get-Service 'MSSQL$SQLEXPRESS'`: abhi bhi `Running`.
7. PC restart karein, phir `powershell -ExecutionPolicy Bypass -File .\start.ps1`: dobara chalna chahiye.
8. `setup.ps1` dobara chalayein: kuch install nahi hona chahiye, aur `.env` nahi badalni chahiye.

## B. PC jahan SQL Server aur SentinelDb pehle se hain

Pehle ginti aur backup:

```powershell
.\stop.ps1
Copy-Item .env "$env:USERPROFILE\Desktop\env-pehle.txt"
$q = "SET NOCOUNT ON; SELECT t.name, SUM(p.rows) AS row_count FROM sys.tables t JOIN sys.partitions p ON p.object_id = t.object_id AND p.index_id IN (0,1) GROUP BY t.name ORDER BY t.name"
function Get-RowCounts { $c = New-Object System.Data.SqlClient.SqlConnection 'Server=localhost\SQLEXPRESS;Database=SentinelDb;Integrated Security=true;TrustServerCertificate=true'; $c.Open(); $r = $c.CreateCommand(); $r.CommandText = $q; $t = New-Object System.Data.DataTable; $t.Load($r.ExecuteReader()); $c.Close(); $t | Format-Table | Out-String }
Get-RowCounts | Set-Content "$env:USERPROFILE\Desktop\pehle.txt"
```

SentinelDb abhi bana hi na ho to `Get-RowCounts` error dega: yeh theek hai, setup use banayega.

1. `powershell -ExecutionPolicy Bypass -File .\setup.ps1 -NoStart` chalayein. Database wale hisse mein `is ready: all required tables are there.` aana chahiye, `creating` nahi.
2. Ginti dobara lein aur milayein. Koi farq nahi aana chahiye:

```powershell
Get-RowCounts | Set-Content "$env:USERPROFILE\Desktop\baad.txt"
Compare-Object (Get-Content "$env:USERPROFILE\Desktop\pehle.txt") (Get-Content "$env:USERPROFILE\Desktop\baad.txt")
Compare-Object (Get-Content .env) (Get-Content "$env:USERPROFILE\Desktop\env-pehle.txt")
```

`.env` mein farq sirf un keys ka ho sakta hai jo pehle khali thin. Test ke baad Desktop wali `env-pehle.txt` delete kar dein: us mein secrets hain.

### Database ki hifazat ka test (farzi databases par)

`SentinelDb` ko haath na lagayein. SSMS mein `SentinelTest1` (sirf ek table `CameraFeeds`) aur `SentinelTest2` (ek table `Invoices`) banayein. `.env` mein `Database=` ka naam baari baari badal kar yeh chalayein:

```powershell
sentinel-django\.venv\Scripts\python sentinel-django\tools\provision.py database
```

| Database | Hona chahiye |
|---|---|
| `SentinelTest1` | `has only part of the Sentinel schema ... Nothing was changed.`, exit code 1 |
| `SentinelTest2` | `is not empty and has no Sentinel tables ... Nothing was changed.`, exit code 1 |
| naya naam, jaise `SentinelTest3` | database aur 11 tables bante hain, exit code 0 |

Baad mein `.env` mein `Database=SentinelDb` wapas karein.

## C. Start aur Stop

| Test | Hona chahiye |
|---|---|
| `.\start.ps1` do dafa | doosri dafa `already running`, naya process nahi |
| `.\stop.ps1` do dafa | doosri dafa `not running`, exit code 0 |
| Alag window mein `python -c "import time; time.sleep(600)"`, phir `.\stop.ps1` | woh Python chalta rehta hai |
| SQL Server service band karke `.\start.ps1` | `The SQL Server service ... is stopped`, kuch start nahi hota |
| `.\start.ps1 -Simulator` | dashboard par nakli camera aur aag |

## D. Automatic tests

Tests apna alag database (`test_SentinelDb_django`) banate aur baad mein drop karte hain; `SentinelDb` ko nahi chhoote. Yeh `.env` nahi parhte, is liye SQLEXPRESS batana parta hai:

```powershell
cd sentinel-django
$env:ConnectionStrings__Sentinel = 'Server=localhost\SQLEXPRESS;Database=SentinelDb;Trusted_Connection=True;TrustServerCertificate=True'
.\.venv\Scripts\python manage.py test --noinput
Remove-Item Env:ConnectionStrings__Sentinel
```

## E. Aakhri checklist

- [ ] Setup: naye PC par bina haath ke install, database aur login
- [ ] Setup dobara: kuch nahi badla
- [ ] Start: Django aur AI dono ready; doosri dafa start se duplicate nahi
- [ ] Stop: ports 5291 aur 8008 free; SQL Server aur doosre Python chalte rahe
- [ ] Database: row counts pehle aur baad mein barabar; adhoora database chhua nahi gaya
- [ ] `.env`: purani values wahi; koi secret screen ya `logs` mein nahi

## Masla ho to

- Administrator wale hisse ka log: `logs\setup-machine.log`. SQL Server ka apna: `C:\Program Files\Microsoft SQL Server\160\Setup Bootstrap\Log\Summary.txt`.
- Application ke logs: `logs\supervisor.log`, `logs\django.log`, `logs\ai.log`.
- Kuch Windows 11 / NVMe disks par SQL Server start nahi hota (sector size 4 KB se bara). Setup yeh pehchan kar Microsoft ka hal dikhata hai; use khud lagana aur PC restart karna hota hai.

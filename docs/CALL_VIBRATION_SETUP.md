# Setting up call-triggered vibration on the person's iPhone (caregiver guide)

**What this does.** When Ring sees a doorbell press or motion, Heed phones the person. Each alert type calls from a different number. The
number is saved on their iPhone as a contact with its own vibration, so the phone buzzes a different pattern for each alert, even when
locked or silent. Nothing needs to be installed on their phone. (Hand-tested on an iPhone: locked, silent switch on, Sleep Focus, pocket, nightstand.)

**Before you start:** the person (or their guardian) must agree to automated calls from Heed. You tick consent in Heed when you add the phone number.
Do this with the person present and their phone in your hand.

## 1. Check the phone's settings (5 minutes)
1. **Settings > Sounds & Haptics:** turn on **Vibrate on Silent** and **Vibrate on Ring**; make sure **System Haptics** is on.
2. **Low Power Mode** off.
3. **Calls on Other Devices:** iOS 18 or later: Settings > Apps > Phone > Calls on Other Devices. iOS 17 or earlier: Settings > Phone > Calls on Other Devices.
   Turn off **Allow Calls on Other Devices**, or switch off each Mac, iPad and Watch. Otherwise a call can ring on another device instead of the phone
   (this happened in our first test: the call went to a Mac signed into the same Apple Account).
4. **Focus (Do Not Disturb / Sleep):** in each Focus they use, allow calls from the Heed contacts (Settings > Focus > the Focus > People > Allow Calls From).
   Our test passed with Sleep Focus on; the exact Focus configuration was not recorded, so re-test with theirs.

## 2. Add the Heed contacts
Download `contacts.vcf` from Heed (`/api/people/<id>/contacts.vcf`) and open it on their phone: you get five contacts (Heed Door, Heed Visitor,
Heed Package, Heed Problem, Heed Test). The contact note holds the tap script.

## 3. Record each vibration, one per contact
Settings > Sounds & Haptics > Ringtone > Haptics > **Create New Vibration**. Tap the script below, save it with the contact's name, then in Contacts open that
contact > Edit > Ringtone > Haptics and choose it. (iPhone records your taps as a rhythm: exact timing is not needed, the **number of taps** is what matters.)
Count steadily at about four or five counts per second; "buzz" = press and hold about half a second, then pause.

| Contact | Taps (after the buzz and a pause) | Total taps |
|---|---|---|
| Heed Package | rest TAP rest TAP rest rest | 2 |
| Heed Door | TAP rest rest TAP TAP rest | 3 |
| Heed Visitor | TAP TAP TAP rest rest TAP | 4 |
| Heed Problem | (two buzzes) TAP rest rest rest rest rest | 1 |
| Heed Test | TAP TAP TAP TAP TAP rest | 5 |

The exact scripts for this person come from Heed (they change if you swap letters after the perception test).

## 4. Prove it
Use Heed's **test** button for each contact with the phone locked, then silent, then in the person's usual Focus. Ask them to tell you which was which,
and record the answers (the perception test). If two patterns are confused, change one in Heed (it refuses swaps that are too similar), re-record, and retest.

## 5. Keep it working
- A new phone, a deleted contact or a changed Focus silently breaks this. Heed will place periodic test calls and ask you to confirm (planned).
- Answering the call counts as acknowledging the alert; a missed alert goes to you.
- If the Heed numbers get labelled "Spam Likely", the saved contact name usually still shows; tell us if it does not.
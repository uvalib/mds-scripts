"""
Author: Ethan Gruber
Date: October 2026
Function: Iterate through ckeys in spreadsheet to download MARC file from getMarc API and replace deprecrated subject term with new one, in correct MARC field
"""

import csv, re, os, requests, math, unicodedata, codecs
from pymarc import MARCReader, MARCWriter
from pymarc import Record, Field, Subfield, Indicators

ROWS = 100
INFILE = "marc/subjects.mrc"
OUTFILE = "marc/subjects-updated.mrc"

#download MARC from API with a batch of ckeys
def download_marc(ckeys):
    print("Downloading MARC")
    
    marc = ""
    total = len(ckeys)
    page = 0 #start page at 0 for the beginning
    
    #write aggregated MARC file
    if not os.path.exists("marc"):
        os.makedirs("marc")
    
    with open(INFILE, 'wb') as out:
    
        while (page * ROWS) < total:
            start = page * ROWS
            end = (page + 1) * ROWS
            
            print("Page", str(page + 1), "of", str(math.ceil(total / ROWS)))
            
            ckey_param = ','.join(ckeys[start:end])
            
            #fetch and append MARC to marc variable
            url = "https://ils.lib.virginia.edu/uhtbin/getMarc?ckey=" + ckey_param + "&type=marc21"   
            response = requests.get(url)      
            marc += response.text
            
            page = page + 1
    

    
    with open(INFILE, 'w', encoding="utf-8") as file:
        file.write(marc)

def fix(s):
    # Try the exact reversal first, in case the control bytes survived
    try:
        return unicodedata.normalize("NFC", s.encode("latin-1").decode("utf-8"))
    except (UnicodeEncodeError, UnicodeDecodeError):
        pass

    # Ì not followed by a visible continuation byte (0x80-0xBF) lost its second byte
    lost = '\u00cc(?![\u0080-\u00bf])'

    s = re.sub('I' + lost, 'I\u0307', s)                                   # İ (dotted capital I)
    s = re.sub('([aeiouAEIOU])' + lost, lambda m: m.group(1) + '\u0301', s)  # guess: acute accent
    s = s.replace('\u00cc\u00a7', '\u0327')                                # combining cedilla
    return unicodedata.normalize("NFC", s)

def main():
    count = 0
    ckeys = []
    marc = ""
   
    csv_data = list(csv.DictReader(open('new.csv', newline='', encoding="utf-8")))
    
     #read unique Sirsi ckeys    
    for row in csv_data:
        if len(row["Catalog Id / Virgo link"]) > 0:
            ckey = "u" + row["Catalog Id / Virgo link"]
            if ckey not in ckeys:                                        
                ckeys.append(ckey)
                    
    
    #if the MARC data file doesn't exist, then fetch all related ckeys from getMarc API and combine into subjects.marc
    if not os.path.exists(INFILE):
        download_marc(ckeys)
    else:
        print("MARC already downloaded")
    
    #delete updated marc file if it exists
    if os.path.exists(OUTFILE):
        os.remove(OUTFILE)
    
    #open file for processing    
    reader = MARCReader(open(INFILE, 'rb'), to_unicode=True, force_utf8=True)
    for record in reader:
        id = record["001"].value().replace("u", "")
        
        #fetch related 651 rows from the CSV file            
        rows = []
        for row in csv_data:
            if row["Catalog Id / Virgo link"] == id:
                rows.append(row)
                
        
        for f in record.get_fields('651'):
            field = f.subfields_as_dict()
            
            #create a string that matches the structure of the tag in the CSV file
            string_match = ""
            position = 0
            subfield_order = []
            for k, v in field.items():
                #ensure the subfield order is restored from the original when inserting a replacement row
                subfield_order.append(k)        
                
                #split repeatable subfields and order them sequentially    
                if k != "a":
                    string_match += f"|{k}"
                elif k == "a" and position > 0:
                    #a subfield will appear in string following 6 subfield
                    string_match += f"|{k}"
                    
                string_match += f"|{k}".join(v)
                
                position += 1
            
            
            string_match += "|?UNAUTHORIZED"
            #print(string_match)
            
            #iterate through CSV rows associated with ckey to look to see if it matches an invalid subject
            for row in rows:
                if row["Tag value"] == string_match:
                    
                    #only add validated fields
                    if len(row["geo"]) > 0:
                        #if geo is false, then this field needs to be moved to a 650
                        if row["geo"] == "false":                                
                            tag = "650"
                        else:             
                            tag = "651"
                        
                        #compile the subfields
                        subfield_values = []                            
                        
                        #Subfields must be reconstructed in the original order, not alpabetical by subfield code
                        for code in subfield_order:
                            if len(row[f"{code}_label"]) > 0:
                                v = row[f"{code}_label"]
                                
                                #split repeatable subfields
                                if "|" in v:
                                    r_subfields = v.split("|")
                                    for r_subfield in r_subfields:
                                        subfield_values.append({"code": code, "value": r_subfield})    
                                else:
                                     subfield_values.append({"code": code, "value": v})                           
                        
                        #append trailing period to final value
                        subfield_values[-1]["value"] = subfield_values[-1]["value"] + "."
                        
                        #construct subfields object for Field
                        subfields = []
                        for subfield in subfield_values:
                            subfields.append(Subfield(code=subfield["code"], value=subfield["value"]))
                                    
                        #add the replacement field                        
                        record.add_ordered_field(
                            Field(
                                tag = tag,
                                indicators = Indicators(' ','0'),
                                subfields = subfields                                   
                                ))
                                
                        #remove the old field
                        record.remove_field(f)
       
        
        #iterate through all fields and subfields here and apply UTF-8 fix
        """
        for f in record.get_fields('100', '110', '111', '130', '245', '264', '520', '600', '610', '611', '630', '647', '648', '650', '651', '655'):
            print(f)
            for subfield in f:                
                print(fix(subfield[1]))
        """
        
        #print(record)
        with open(OUTFILE, 'ab') as out:
            out.write(record.as_marc())

if __name__=="__main__":
    main()
    